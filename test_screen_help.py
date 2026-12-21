"""Fictional screen data only. No capture or model needed."""
import isolated_test_env  # Install test guards before application imports.
import json
import unittest

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from ultron_next import screen_help as help_ui, screen_vision as vision


def response(**changes):
    values = dict(topic="Error", readable=True, visible="HTTP 422", explanation="Missing field",
                  steps=["Check the request"], check="Compare the schema")
    return json.dumps({**values, **changes})


class HelpTests(unittest.TestCase):
    def test_requests(self):
        for subject, topic in [("code","Code"), ("error","Error"), ("terminal output","Terminal"),
                               ("SQL query","SQL"), ("PDF page","Document")]:
            question = "Explain this " + subject
            self.assertEqual(vision.requested_mode(question), "region")
            self.assertEqual(help_ui.resolve("Auto", question), topic)
        self.assertFalse(vision.requested("Explain Python functions"))
        self.assertFalse(vision.requested("Explain this code: print(1)"))

    def test_choice(self):
        self.assertEqual(help_ui.resolve("Auto","Return just the error code"), "Quick answer")
        self.assertEqual(help_ui.resolve("Auto","Why does SQL return only one row?"), "SQL")
        self.assertEqual(help_ui.resolve("Code","Explain this error"), "Code")
        self.assertEqual(help_ui.resolve("Auto","What is happening?"), "Auto")

    def test_topics(self):
        for topic in help_ui.GUIDES:
            _, schema = help_ui.options(topic)
            self.assertEqual(schema["properties"]["topic"]["enum"], [topic])
            self.assertIn("1. Check", help_ui.render(response(topic=topic), "Auto"))

    def test_unreadable(self):
        text = help_ui.render(response(readable=False), "Auto")
        self.assertIn("Zoom", text)
        self.assertNotIn("422", text)

    def test_invalid(self):
        for changes in [dict(steps=[]), dict(steps=["a"]*4), dict(steps=[None]), dict(topic="Code"),
                        dict(visible="x"*1201), dict(readable=1), dict(tool="execute"), dict(check=" ")]:
            with self.assertRaises(ValueError):
                help_ui.render(response(**changes), "Error")

    def test_terminal_setup(self):
        text = help_ui.render(response(topic="Terminal", steps=["pip install pandas"]), "Auto")
        self.assertNotIn("pip install", text)
        self.assertIn("withheld", text)


class LocalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())
        self.preview = vision.Preview(b"\x89PNG\r\n\x1a\nfictional", "Explain this error")
        self.calls = []
        self.reply = dict(done=True, message=dict(content=response(visible="token=fictional")))

        def handler(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.calls.append(json.loads(request.content))
            if request.url.path == "/api/show":
                return httpx.Response(200,json={"capabilities":["completion","vision"]})
            return httpx.Response(200,json=self.reply)
        self.transport = mock_ollama(handler, vision=True)

    async def test_once(self):
        self.assertFalse(self.preview.approve("unknown"))
        self.assertTrue(self.preview.approve("Auto"))
        self.assertFalse(self.preview.approve("Document"))
        text = await vision.analyze(self.preview, self.transport)
        self.assertIn("Likely cause",text)
        self.assertNotIn("fictional",text)
        self.assertIn("[redacted]",text)
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(self.preview, self.transport)
        self.assertEqual(len(self.calls),2)
        body = self.calls[-1]
        self.assertEqual(body["format"]["properties"]["topic"]["enum"],["Error"])
        self.assertEqual(len(body["messages"][-1]["images"]),1)
        self.assertNotIn("tools",body)

    async def test_cancel(self):
        self.preview.approve("SQL")
        self.preview.cancel.set()
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(self.preview,self.transport)
        self.assertFalse(self.calls)
        self.assertIsNone(self.preview.image)

    async def test_bad_response(self):
        self.preview.approve("Document")
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(self.preview,self.transport)

    async def test_quick(self):
        self.preview.approve()
        self.reply["message"]["content"] = "422"
        self.assertEqual(await vision.analyze(self.preview,self.transport),"422")
        self.assertNotIn("format",self.calls[-1])
