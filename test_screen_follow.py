import isolated_test_env  # Install test guards before application imports.
import json
import unittest
from time import monotonic
from unittest.mock import Mock

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from ultron_next import screen_vision as vision
from ultron_next.desktop import Window


class DiscussionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())

    def request(self, seconds=300):
        return vision.FollowUp("personal", monotonic()+seconds,"HTTP 422: missing field","Why here?")

    def test_routing(self):
        for question in ("Why did they use async here?", "Can you give me a simpler example?",
                         "Explain step 2", "Why?", "How does that work?"):
            self.assertTrue(vision.follow_question(question),question)
        for question in ("Open Calculator", "yes", "start a new chat","What is Python?","/checkin"):
            self.assertFalse(vision.follow_question(question),question)

    def test_no_notebook_search(self):
        client = Mock()
        item = self.request()
        item.prepare_learning(client,"personal")
        self.assertFalse(client.mock_calls)
        with self.assertRaises(vision.ScreenError):
            item.prepare_learning(client,"work")
        self.assertFalse(item.context)

    def test_expired(self):
        with self.assertRaises(vision.ScreenError):
            self.request(-1).take()

    def test_cancel(self):
        item = self.request()
        item.discard()
        with self.assertRaises(vision.ScreenError):
            item.take()

    def test_sensitive_question(self):
        with self.assertRaises(vision.ScreenError):
            vision.FollowUp("personal",monotonic()+30,"something","token=fictional")

    async def test_text_only_once(self):
        calls = []
        def handle(request):
            self.assertEqual(request.url.host,"127.0.0.1")
            if request.url.path.endswith("show"):
                return httpx.Response(200,json={"capabilities":["completion","vision"]})
            body = json.loads(request.content)
            calls.append(body)
            self.assertNotIn("tools",body)
            self.assertNotIn("images",body["messages"][-1])
            self.assertIn("HTTP 422",body["messages"][-1]["content"])
            return httpx.Response(200,json=dict(done=True,message={"content":"Missing ID token=fake"}))
        item = self.request()
        answer = await vision.analyze(item,mock_ollama(handle, vision=True))
        self.assertEqual(answer,"Missing ID [redacted]")
        self.assertFalse(item.context)
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(item,mock_ollama(handle, vision=True))
        self.assertEqual(len(calls),1)

    def test_bounded_context(self):
        app = Mock(data={"scope":"personal"})
        Window.remember_screen(app,"x"*4000)
        expiry = app.discussion["expires"]
        app.screen.preview = self.request()
        Window.remember_screen(app,"previous")
        Window.remember_screen(app,"y"*4000)
        self.assertEqual(app.discussion["expires"],expiry)
        self.assertEqual(len(app.discussion["first"]),3000)
        self.assertNotIn("previous",app.discussion["last"])
        self.assertLess(len(app.discussion["last"]),1500)
        Window.end_follow(app)
        self.assertIsNone(app.discussion)
        self.assertTrue(app.screen.preview.cancel.is_set())
