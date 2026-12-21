"""Only artificial observations and mock HTTP responses."""
import isolated_test_env  # Install test guards before application imports.
import base64
import json
from time import monotonic
import unittest
from unittest.mock import Mock

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from ultron_next import screen_vision as vision, screen_compare as compare
from ultron_next.desktop import Window


class CompareTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())
        self.info = dict(first="HTTP 422", last="PRIVATE FOLLOWUP", scope="personal",
                         expires=monotonic()+300)
        self.image = b"\x89PNG\r\n\x1a\nnew crop"
        self.preview = vision.Comparison(self.image,"Check again",self.info)
        self.result = dict(status="changed",current="HTTP 201 token=private",
                           difference="Different response",check="Read the response")
        self.calls = []

    def handle(self,request):
        self.assertEqual(request.url.host,"127.0.0.1")
        if request.url.path.endswith("show"):
            return httpx.Response(200,json=dict(capabilities=["completion","vision"]))
        self.calls.append(json.loads(request.content))
        return httpx.Response(200,json=dict(done=True,message=dict(content=json.dumps(self.result))))

    async def run_once(self):
        return await vision.analyze(self.preview,mock_ollama(self.handle, vision=True))

    def test_route(self):
        for line in ("Check again. Did I fix it?", "did I fix it?", "Check it again", "What changed?"):
            self.assertTrue(compare.requested(line),line)
        for line in ("check again tomorrow","what changed in Python?", "explain this error"):
            self.assertFalse(compare.requested(line))

    async def test_requires_fresh_permission(self):
        with self.assertRaises(vision.ScreenError):
            await self.run_once()
        self.assertEqual(self.calls,[])

    async def test_changed_and_redacted(self):
        self.result.update(status="similar",check="Resubmit the order")
        self.assertTrue(self.preview.approve("Auto"))
        self.assertFalse(self.preview.approve("Auto"))
        text = await self.run_once()
        self.assertIn("Visible change",text)
        self.assertIn("HTTP 422 to HTTP 201",text)
        self.assertNotIn("Resubmit",text)
        self.assertIn("cannot verify",text)
        self.assertNotIn("private",text)
        self.assertEqual(self.preview.current,"HTTP 201 [redacted]")
        self.assertFalse(self.preview.previous)
        self.assertIsNone(self.preview.image)
        body = self.calls[0]
        self.assertNotIn("tools",body)
        user = body["messages"][-1]
        self.assertEqual(user["images"],[base64.b64encode(self.image).decode()])
        self.assertEqual(json.loads(user["content"])["earlier"],"HTTP 422")
        self.assertNotIn("PRIVATE FOLLOWUP",str(body))
        with self.assertRaises(vision.ScreenError):
            await self.run_once()
        self.assertEqual(len(self.calls),1)

    async def test_similar(self):
        self.preview.approve()
        self.result.update(status="similar",current="HTTP 422",difference="Still present")
        self.assertIn("Same HTTP status",await self.run_once())

    async def test_unclear_preserves_prior(self):
        self.result.update(status="unclear")
        self.preview.approve()
        text = await self.run_once()
        self.assertIn("Unable to compare",text)
        app = Mock(discussion=self.info)
        app.screen.preview = self.preview
        Window.remember_screen(app,text)
        self.assertEqual(self.info["first"],"HTTP 422")

    async def test_wrong_scope(self):
        self.preview.approve()
        with self.assertRaises(vision.ScreenError):
            self.preview.prepare_learning(Mock(),"work")
        self.assertIsNone(self.preview.image)
        self.assertFalse(self.preview.previous)

    async def test_cancelled(self):
        self.preview.approve()
        self.preview.discard()
        with self.assertRaises(vision.ScreenError):
            await self.run_once()
        self.assertFalse(self.calls)

    def test_expired(self):
        self.info["expires"] = monotonic()-1
        self.assertFalse(vision.Comparison(self.image,"Compare",self.info).approve())

    async def test_reject_extra_fields(self):
        self.preview.approve()
        self.result["command"]="run"
        with self.assertRaises(vision.ScreenError):
            await self.run_once()

    async def test_no_certification(self):
        self.preview.approve()
        self.result.update(current="Output",difference="The bug is fixed")
        self.assertIn("Unable to compare",await self.run_once())
        self.assertFalse(self.preview.current)
