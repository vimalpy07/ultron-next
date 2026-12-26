"""Local Windows speech transport. Short-lived microphone access, no audio files."""
from .presentation import write as print, signal
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time


TERMINATE_WAIT = 2.0
KILL_WAIT = 1.0
READER_JOIN_WAIT = 1.0


class SpeechError(Exception):
    pass


class VoiceExit(Exception):
    pass


def keyboard():
    import msvcrt
    if msvcrt.kbhit():
        return msvcrt.getwch()
    return ""


def receive(stream, replies):
    try:
        for line in stream:
            replies.put(json.loads(line))
    except (OSError, ValueError):
        pass
    finally:
        replies.put(None)


class Speech:
    def __init__(self, key=keyboard):
        self.process = None
        self.reader = None
        self.key = key
        self.whisper = None
        self._close_lock = threading.Lock()
        self._pipes = []
        self.cleanup_ok = True

    def open(self):
        if os.name != "nt":
            raise SpeechError("Voice requires Windows.")
        if self.process is not None or self.reader is not None:
            if not self.close():
                raise SpeechError("Previous speech process is still stopping.")
        self._pipes = []
        self.cleanup_ok = True
        binary = Path(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        self.process = subprocess.Popen(
            [str(binary), "-NoProfile", "-NonInteractive", "-File", str(Path(__file__).with_suffix(".ps1"))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, encoding="utf-8",
            env={k: v for k, v in os.environ.items() if k.upper() in
                 {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE", "APPDATA",
                  "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "SYSTEMDRIVE"}})
        self.replies = queue.Queue()
        self.reader = threading.Thread(target=receive, args=(self.process.stdout, self.replies), daemon=True)
        self.reader.start()
        caps = self.wait(12)
        self.recognizers = caps["recognizers"]
        self.voices = caps["voices"]
        self.english = self.locale(self.recognizers, "en")
        self.locale(self.voices, "en")

    @staticmethod
    def locale(installed, code):
        for name in installed:
            if name.lower().startswith(code + "-"):
                return name
        raise SpeechError(f"Missing Windows speech component for {code}.")

    def close(self):
        """Stop the helper and reader with bounded waits. Safe to call again."""
        with self._close_lock:
            ok = True
            proc = self.process
            reader = self.reader
            alive = False
            if proc is not None:
                try:
                    alive = proc.poll() is None
                except Exception:
                    alive = True
                if alive:
                    try:
                        proc.terminate()
                    except Exception:
                        ok = False
                    try:
                        proc.wait(timeout=TERMINATE_WAIT)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except Exception:
                            ok = False
                        try:
                            proc.wait(timeout=KILL_WAIT)
                        except subprocess.TimeoutExpired:
                            ok = False
                        except Exception:
                            ok = False
                    except Exception:
                        ok = False
                else:
                    try:
                        proc.wait(timeout=0)
                    except Exception:
                        pass
                try:
                    alive = proc.poll() is None
                except Exception:
                    alive = True
                if alive:
                    ok = False
                elif self.process is proc:
                    self.process = None
            streams = []
            if proc is not None:
                for name in ("stdin", "stdout", "stderr"):
                    stream = getattr(proc, name, None)
                    if stream is not None and stream not in streams:
                        streams.append(stream)
            for stream in self._pipes:
                if stream not in streams:
                    streams.append(stream)
            remaining = []
            for stream in streams:
                if getattr(stream, "closed", False):
                    continue
                try:
                    stream.close()
                except Exception:
                    ok = False
                    remaining.append(stream)
            self._pipes = remaining
            if reader is not None:
                if reader is threading.current_thread():
                    ok = False
                else:
                    try:
                        reader.join(timeout=READER_JOIN_WAIT)
                    except Exception:
                        ok = False
                    try:
                        still_alive = reader.is_alive()
                    except Exception:
                        still_alive = True
                    if still_alive:
                        ok = False
                    elif self.reader is reader:
                        self.reader = None
            self.cleanup_ok = ok
            return ok

    def wait(self, timeout, speaking=False):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            key = self.key()
            if key == "\x1b":
                raise VoiceExit()
            if speaking and key == " ":
                if not self.close():
                    raise SpeechError("Windows speech did not stop cleanly. Close and restart voice.")
                self.open()
                return {"interrupted": True}
            try:
                result = self.replies.get(timeout=0.05)
            except queue.Empty:
                continue
            if not isinstance(result, dict) or "error" in result:
                raise SpeechError("Windows speech unavailable. Check engine, audio device and permission.")
            return result
        raise SpeechError("Windows speech stopped responding.")

    def request(self, mode, culture, timeout, **data):
        if self.key() == "\x1b":
            raise VoiceExit()
        self.process.stdin.write(json.dumps(dict(mode=mode, culture=culture, **data)) + "\n")
        self.process.stdin.flush()
        return self.wait(timeout, speaking=mode == "say")

    def configure(self, language):
        if language == "tamil":
            self.locale(self.voices, "ta")
        directory = os.getenv("NEXT_WHISPER_DIR")
        if directory:
            from .offline_asr import LocalDictation
            self.whisper = LocalDictation(directory, self.key)
            self.whisper.check_language(language)
        elif language in {"tamil", "tanglish"}:
            self.locale(self.recognizers, "ta")

    def listen(self, mode, language="english"):
        if mode == "talk" and self.whisper:
            return self.whisper.listen(language)
        code = "ta" if mode == "talk" and language in {"tamil", "tanglish"} else "en"
        culture = self.locale(self.recognizers, code)
        seconds = {"wake": 4, "talk": 12, "approve": 10}[mode]
        signal("Listening")
        print(f"[MIC ON | {mode} | {culture}] Esc exits voice", flush=True)
        result = self.request(mode, culture, seconds + 25, wait=seconds)
        signal("Processing")
        print("[MIC OFF]", flush=True)
        return result

    def say(self, text):
        code = "ta" if any("\u0b80" <= ch <= "\u0bff" for ch in text) else "en"
        culture = self.locale(self.voices, code)
        signal("Speaking")
        print("[Speaking | Space interrupts | Esc exits]", flush=True)
        return self.request("say", culture, 120, text=text[:1000]).get("ok", False)
