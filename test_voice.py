"""Never use microphone, speakers, real notes or network providers in this suite."""
import isolated_test_env  # Install test guards before application imports.
from dataclasses import replace
import json
from unittest.mock import Mock, patch
import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence
from fastapi.testclient import TestClient

from start import CheckIns, run
from test_core import Isolated
from ultron_next.api import create_app
from ultron_next.gateway import Gateway
from ultron_next.offline_asr import LocalDictation
from ultron_next.speech import Speech, SpeechError, VoiceExit
from ultron_next.voice import heard, run_voice, turn


class Audio:
    def __init__(self, *phrases):
        self.phrases = iter(phrases)
        self.modes = []
        self.output = []
        self.opened = self.closed = False

    def open(self):
        self.opened = True

    def configure(self, language):
        self.language = language

    def listen(self, mode, language):
        self.modes.append(mode)
        phrase = next(self.phrases, None)
        if phrase is None:
            raise VoiceExit()
        text, confidence = phrase if isinstance(phrase, tuple) else (phrase, .98)
        return {"text":text, "confidence":confidence}

    def say(self, text):
        self.output.append(text)
        return True

    def close(self):
        self.closed = True


class VoiceTests(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())
        self.calls = []
        self.actions = [dict(action="reminder", value="stretch", seconds=120)]
        def fake(req):
            self.assertEqual(req.url.host, "127.0.0.1")
            body = json.loads(req.content)
            self.calls.append(body)
            text = json.dumps({"steps":self.actions}) if "format" in body else "The answer is four."
            return httpx.Response(200, json={"done": True, "message": {"content": text}})
        cfg = replace(self.cfg, ollama_model="test:local")
        self.api = self.enterContext(TestClient(create_app(cfg, Gateway(cfg, mock_ollama(fake))),
                                                headers=self.headers))
        self.checks = CheckIns()
        self.sessions = {}
        self.output = self.enterContext(patch("builtins.print"))

    def session(self, *phrases):
        audio = Audio(*phrases)
        run_voice(self.api, self.checks, self.sessions, "english", "balanced", audio)
        return audio

    def request(self, audio, **kwargs):
        return turn(self.api, self.checks, self.sessions, audio, "remind me to stretch",
                    "english", "balanced", **kwargs)

    def pending(self):
        return self.api.app.state.store.diagnostics()["pending"]

    def test_console_default_off(self):
        with patch("builtins.input", side_effect=["voice status", "quit"]), patch("start.run_voice") as fn:
            run(self.api)
            fn.assert_not_called()

    def test_cloud_denied(self):
        self.checks.local = False
        self.assertFalse(self.session().opened)

    def test_wake_and_follow_up(self):
        audio = self.session("hey ultron", "What is two plus two?", "And why?", "", "stop listening")
        self.assertEqual(audio.modes, ["wake","talk","talk","talk","wake"])
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(len(self.calls), 2)
        self.assertIn("The answer is four.", str(self.calls[1]))
        self.assertTrue(audio.closed)

    def test_false_wake_and_low_confidence(self):
        audio = self.session("random", ("hey ultron", .4), "hey ultron", ("unclear", .2))
        self.assertFalse(self.calls)
        self.assertEqual(audio.modes[-1], "wake")

    def test_cancellation_and_noise(self):
        for phrase in ("cancel plan", "yes", ("confirm step", .84), ("confirm step", float("nan"))):
            self.assertIn("Cancelled", self.request(Audio(phrase)))
        self.assertEqual(self.pending(), 0)

    def test_voice_approval(self):
        self.assertIn("scheduled", self.request(Audio("confirm step")))
        self.assertEqual(self.pending(), 1)

    def test_second_declined(self):
        self.actions.insert(0, dict(action="focus", value="work", seconds=120))
        self.request(Audio("confirm step", "cancel plan"))
        self.assertEqual(self.checks.context.focus, "off")
        self.assertEqual(self.pending(), 0)

    def test_timeout(self):
        self.request(Audio("confirm step"), clock=iter([0,91]).__next__)
        self.assertEqual(self.pending(), 0)

    def test_missing_duration(self):
        self.actions[0]["seconds"] = 0
        audio = Audio("10 minutes","confirm step")
        self.request(audio)
        self.assertEqual(audio.modes, ["talk","approve"])
        self.assertEqual(self.pending(), 1)

    def test_sensitive_action_denied(self):
        self.actions.append(dict(action="remember",value="new memory",seconds=0))
        audio = Audio("confirm step","confirm step")
        self.assertIn("keyboard", self.request(audio))
        self.assertFalse(audio.modes)
        self.assertEqual(self.pending(), 0)

    def test_spoken_commands_do_not_reach_console(self):
        self.session("hey ultron", "/provider gemini", "/context on")
        self.assertFalse(self.checks.context.enabled)
        self.assertTrue(self.checks.local)

    def test_private_announcements(self):
        self.checks.notice.set()
        self.checks.due.set()
        audio = self.session()
        self.assertEqual(len(audio.output), 2)
        self.assertNotIn("stretch", str(audio.output))
        self.checks.context.set_focus("meeting")
        self.checks.notice.set()
        self.assertFalse(self.session().output)

    def test_interruption_prevents_approval(self):
        audio = Audio("confirm step")
        audio.say = Mock(return_value=False)
        self.request(audio)
        self.assertFalse(audio.modes)
        self.assertEqual(self.pending(), 0)

    def test_escape_and_space(self):
        with self.assertRaises(VoiceExit):
            Speech(key=lambda:"\x1b").wait(1)
        speech = Speech(key=lambda:" ")
        with patch.object(speech,"close") as close, patch.object(speech,"open") as reopen:
            self.assertTrue(speech.wait(1, speaking=True)["interrupted"])
            close.assert_called_once()
            reopen.assert_called_once()

    def test_device_failure_closes_helper(self):
        audio = Audio()
        audio.listen = Mock(side_effect=OSError())
        run_voice(self.api, self.checks, {}, "english", "balanced", audio)
        self.assertTrue(audio.closed)

    def test_optional_model_no_download(self):
        with self.assertRaises(SpeechError):
            LocalDictation("relative",lambda:"")
        with self.assertRaises(SpeechError):
            Speech.locale(["en-US"],"ta")

    def test_tamil_text_passed_through(self):
        tamil = "\u0bb5\u0ba3\u0b95\u0bcd\u0b95\u0bae\u0bcd"
        self.assertEqual(heard(Audio(tamil),"talk","tamil"), tamil)

    def test_guided_reminder(self):
        self.session("hey ultron","set a reminder","drink water","10 minutes","confirm step")
        self.assertEqual(self.pending(), 1)
        self.assertFalse(self.calls)

    def test_guided_cancel(self):
        self.session("hey ultron","set a reminder","drink water","10 minutes","cancel plan")
        self.assertEqual(self.pending(), 0)

    def test_spoken_exit(self):
        audio = self.session("hey ultron", "stop listening")
        self.assertTrue(audio.closed)
        self.assertFalse(self.calls)
