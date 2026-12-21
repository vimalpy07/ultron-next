import isolated_test_env  # Install test guards before application imports.
import json
import unittest
from unittest.mock import Mock

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from ultron_next import screen_help, screen_vision as vision


def note(text, **extra):
    return {"kind":"preference", "scope":"personal", "source":"owner", "text":text, **extra}


class LearningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())
        self.client = Mock()
        self.preview = vision.Preview(b"\x89PNG\r\n\x1a\nexample", "Explain this error")

    def test_default_and_quick_skip_memory(self):
        for mode, scope in [("Auto",None), ("Quick answer","personal")]:
            preview = vision.Preview(b"x", vision.DEFAULT)
            preview.approve(mode, scope=scope)
            preview.prepare_learning(self.client,"personal")
        self.client.post.assert_not_called()

    def test_scope_change(self):
        self.preview.approve("Code",scope="personal")
        with self.assertRaises(vision.ScreenError):
            self.preview.prepare_learning(self.client,"work")
        self.client.post.assert_not_called()

    def test_cancelled(self):
        self.preview.approve("Code",scope="personal")
        self.preview.discard()
        with self.assertRaises(vision.ScreenError):
            self.preview.prepare_learning(self.client,"personal")
        self.client.post.assert_not_called()

    def test_exclusions(self):
        rows = [note("simple examples", scope="work"), note("plain English", source="chat"),
                note("step by step",kind="discussion"), note("I dislike brief answers"),
                note("short answers",kind="goal"),note("I build robots",kind="fact")]
        self.assertEqual(screen_help.learning_hints(rows,"personal"),())

    def test_limit_and_duplicates(self):
        rows = [note("I prefer simple examples",kind="fact"),note("simple examples"),
                note("step by step"),note("brief")]
        hints = screen_help.learning_hints(rows,"personal")
        self.assertEqual(len(set(hints)),2)
        self.assertIn("worked example",hints[0])

    async def test_only_fixed_hints_leave_notebook(self):
        self.client.post.return_value.raise_for_status.return_value.json.return_value = [
            note("I prefer simple examples. UNIQUE_PRIVATE_TEXT"), note("brief",scope="work")]
        self.preview.approve("Auto",scope="personal")
        self.preview.prepare_learning(self.client,"personal")
        def handler(request):
            if request.url.path == "/api/show":
                return httpx.Response(200,json={"capabilities":["completion","vision"]})
            system = json.loads(request.content)["messages"][0]["content"]
            self.assertIn("small worked example",system)
            self.assertNotIn("75 words",system)
            self.assertNotIn(b"UNIQUE_PRIVATE_TEXT",request.content)
            data = dict(readable=True,topic="Error",visible="422",explanation="Missing ID",
                        steps=["Check ID"],check="Compare fields")
            return httpx.Response(200,json={"done":True,"message":{"content":json.dumps(data)}})
        result = await vision.analyze(self.preview,mock_ollama(handler, vision=True))
        self.assertIn("Learning preferences included",result)
        self.assertFalse(self.preview.hints)
        self.assertIsNone(self.preview.image)
