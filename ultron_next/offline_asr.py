"""Optional user-supplied faster-whisper directory. No automatic installation."""
from .presentation import write as print, signal
from pathlib import Path

from .speech import SpeechError, VoiceExit


class LocalDictation:
    def __init__(self, directory, key):
        self.key = key
        path = Path(directory)
        required = ("model.bin", "config.json", "tokenizer.json")
        if not path.is_absolute() or not all((path / name).is_file() for name in required):
            raise SpeechError("NEXT_WHISPER_DIR must be an absolute, complete local model directory.")
        try:
            import numpy
            import sounddevice
            from faster_whisper import WhisperModel
            self.np, self.device = numpy, sounddevice
            self.model = WhisperModel(str(path), local_files_only=True, device="cpu", compute_type="int8")
        except Exception:
            raise SpeechError("Local dictation needs a compatible model, faster-whisper, numpy and sounddevice.") from None

    def check_language(self, language):
        if language in {"tamil", "tanglish"} and not self.model.model.is_multilingual:
            raise SpeechError("Tamil and Tanglish dictation need a multilingual local model.")

    def listen(self, language):
        self.check_language(language)
        chunks = []
        started = quiet = 0
        signal("Listening")
        print("[MIC ON | offline dictation | Esc exits]", flush=True)
        try:
            with self.device.InputStream(samplerate=16000, channels=1, dtype="float32") as stream:
                for i in range(200):
                    if self.key() == "\x1b":
                        raise VoiceExit()
                    frame, overflow = stream.read(1600)
                    if overflow:
                        raise SpeechError("Audio was interrupted. Please retry.")
                    chunks.append(frame[:, 0].copy())
                    if self.np.mean(frame * frame) > 0.0001:
                        started += 1
                        quiet = 0
                    else:
                        quiet += 1
                    if (started and quiet >= 12) or (not started and i >= 119):
                        break
        except (VoiceExit, SpeechError):
            raise
        except Exception:
            raise SpeechError("Could not capture local audio.") from None
        finally:
            signal("Processing")
            print("[MIC OFF]", flush=True)
        if started < 2:
            return {"text": "", "confidence": 0}
        try:
            locale = {"english": "en", "tamil": "ta"}.get(language)
            segments, _ = self.model.transcribe(self.np.concatenate(chunks), language=locale,
                                                condition_on_previous_text=False, beam_size=2)
            text = " ".join(s.text.strip() for s in segments if s.no_speech_prob < .45 and s.avg_logprob > -1)
            return {"text": text, "filtered": True}
        except Exception:
            raise SpeechError("Local transcription failed.") from None
