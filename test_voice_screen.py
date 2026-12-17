"""Local voice and screen handoff tests. No live devices or database."""
import isolated_test_env  # Install test guards before application imports.
import unittest
from threading import Lock
from unittest.mock import Mock, patch

from test_voice import Audio
from ultron_next import voice_screen, screen_vision as vision
from ultron_next.desktop_session import Session
from ultron_next.voice import run_voice
from ultron_next.speech import VoiceExit


class SpokenScreenTests(unittest.TestCase):
    def setUp(self):
        self.checks = Mock(local=True, scope="personal", lock=Lock())
        self.checks.due.is_set.return_value = self.checks.notice.is_set.return_value = False
        self.client = Mock()
        self.desktop = Session()

    def test_english_requests(self):
        for phrase in ("Explain this code", "What's wrong with this code?", "Read my screen",
                       "Hey Ultron, explain this PDF"):
            self.assertEqual(voice_screen.route(phrase,False),"region")
        self.assertEqual(voice_screen.route("Check again. Did I fix it?",True),"compare")
        self.assertEqual(voice_screen.route("Explain it more simply",True),"follow")
        for phrase in ("confirm step","yes","start voice","set a reminder","approve"):
            self.assertIsNone(voice_screen.route(phrase,True))
        self.assertIsNone(voice_screen.route("Explain it more simply",False))

    def test_voice_loop(self):
        audio = Audio("hey ultron","Explain this code","Explain it more simply",
                      "Check again","stop listening")
        with patch.object(self.desktop,"spoken_screen",side_effect=[
                ("A loop",True),("Repeats",True),("Changed",True)]) as handle, patch("builtins.print"):
            run_voice(self.client,self.checks,{},"english","balanced",audio,desktop=self.desktop)
        self.assertEqual([call.args[2] for call in handle.call_args_list],["region","follow","compare"])
        self.assertEqual(audio.output[1:],["A loop","Repeats","Changed"])
        self.assertTrue(audio.closed)
        self.assertFalse(self.client.mock_calls)

    def test_decline_never_calls_model(self):
        def decline(event,value):
            if event=="voice_screen":
                value.resolve()
        self.desktop.post=decline
        with patch.object(vision,"analyze") as analyze:
            reply,ok = self.desktop.spoken_screen(self.client,self.checks,"region","Explain this code")
            self.assertFalse(ok)
            self.assertIn("cancelled",reply)
            analyze.assert_not_called()
            self.assertFalse(self.client.mock_calls)

    def test_stop_before_handoff(self):
        self.desktop.stop_voice.set()
        with self.assertRaises(VoiceExit):
            self.desktop.spoken_screen(self.client,self.checks,"region","Explain this code")
        self.assertTrue(self.desktop.events.empty())

    def test_reject_stale_permission(self):
        req = voice_screen.Request("region","Explain this code","personal")
        req.deadline = 0
        preview = vision.Preview(b"test",req.question)
        self.assertFalse(req.resolve(preview))
        self.assertIsNone(preview.image)

    def test_preview_cannot_be_replaced(self):
        req = voice_screen.Request("region","Explain this code","personal")
        self.assertTrue(req.resolve())
        preview = vision.Preview(b"test",req.question)
        self.assertFalse(req.resolve(preview))
        self.assertIsNone(req.preview)
        self.assertIsNone(preview.image)

    def test_missing_or_foreign_context(self):
        for info in (None,dict(scope="work",expires=1e12),dict(scope="personal",expires=0)):
            window = Mock(voice=True,finished=False,session=self.desktop,discussion=info,
                          data=dict(provider="ollama",scope="personal",pending=False))
            window.screen.waiting=False
            req = voice_screen.Request("compare","Check again","personal")
            voice_screen.review(window,req)
            self.assertTrue(req.ready.is_set())
            self.assertIsNone(req.preview)
            window.screen.start.assert_not_called()

    def test_follow_no_capture(self):
        window = Mock(voice=True,finished=False,session=self.desktop,
                      data=dict(provider="ollama",scope="personal",pending=False))
        window.discussion=dict(scope="personal",expires=1e12,first="visible error",last="earlier")
        window.screen.waiting=False
        req = voice_screen.Request("follow","Why here?","personal")
        voice_screen.review(window,req)
        self.assertIsInstance(req.preview,vision.FollowUp)
        self.assertIn("visible error",req.preview.take())
        window.screen.start.assert_not_called()

    def test_bounded_speech(self):
        text = voice_screen.speakable("**detail** "*300)
        self.assertLessEqual(len(text),1000)
        self.assertNotIn("*",text)
        self.assertIn("Conversation",text)
