"""Disposable English profile import tests."""
import isolated_test_env  # Install test guards before application imports.
from types import SimpleNamespace
from unittest.mock import patch

from test_core import Isolated
from ultron_next.documents import extract, is_document
from ultron_next.gateway import Gateway
from ultron_next.interaction import Dialogue
from ultron_next.orchestration import Coordinator
from ultron_next.personal import intent

CV = """Ava Example
Backend engineer
West City | +1 212 555 0142 | ava@example.org | https://example.org/ava
Professional Summary
I build tools.
Professional Experience
Backend Engineer - North Labs June 2026 - Present
Developed services for mobile applications.
Intern - North Labs Mar 2026 - Jun 2026
Integrated applications. Professional Skills - Python, FastAPI,
PostgreSQL, Docker
Soft Skills - Communication
Education
B.Tech Computing | 2023-2026
Certificates
Data Analytics - Example School
Projects
Kite – Offline notebook : Built a sync engine.
Language - English,Tamil"""


class Documents(Isolated):
    def setUp(self):
        super().setUp()
        self.api = self.client()
        self.coord = Coordinator()
        self.now = 100
        self.dialogue = Dialogue(lambda: self.now)
        self.state = SimpleNamespace(scope="personal", local=True, selection=None)

    def send(self, text):
        with patch("builtins.print") as out:
            self.assertIsNone(self.coord.route(text, self.api, self.state, self.dialogue))
        return str(out.call_args_list)

    def notes(self):
        return self.api.post("/v1/memories/search", json={"scope":"personal"}).json()

    def ask(self, prompt, scope="personal"):
        return self.api.post("/v1/chat", json=dict(provider="ollama", prompt=prompt,
                             scope=scope)).raise_for_status().json()

    def test_preview_private_then_persist(self):
        with patch.object(Gateway, "ask", side_effect=AssertionError), patch.object(Gateway, "interpret", side_effect=AssertionError):
            preview = self.send(CV)
            self.assertIn("Profile review", preview)
            self.assertEqual(self.notes(), [])
            self.send("yes")
            self.assertEqual(len(self.notes()), 7)
            for phrase in ("ava@", "555", "example.org", "https"):
                self.assertNotIn(phrase, preview + "\n".join(note["text"] for note in self.notes()))
            for question, expected in [
                ("Where do I work?", "North Labs"), ("What do I do for a living?", "Backend Engineer"),
                ("What are my technical skills?", "Docker"), ("What projects have I built?", "Kite"),
                ("Where did I study?", "B.Tech"), ("What are my certifications?", "Data Analytics"),
                ("What languages do I speak?", "English"), ("Where have I worked?", "Intern")]:
                data = self.ask(question)
                self.assertIn(expected, data["reply"])
                self.assertTrue(data["memory_ids"])
            self.assertNotIn("Docker", self.ask("Where do I work?")["reply"])
            self.assertNotIn("North Labs", self.ask("Where do I work?", "project/other")["reply"])

    def test_cancel_timeout_and_scope_change(self):
        self.send(CV)
        self.send("no")
        self.send(CV)
        self.now += 90
        self.send("yes")
        self.send(CV)
        self.state.scope = "project/other"
        self.send("yes")
        self.assertFalse(self.notes())

    def test_repeat_and_new_role(self):
        self.send(CV)
        self.send("yes")
        before = self.notes()
        self.send(CV)
        self.assertIsNone(self.dialogue.pending)
        self.send(CV.replace("North Labs June", "South Labs June"))
        self.assertIsNone(self.dialogue.pending)
        self.assertEqual(self.notes(), before)

    def test_scope_and_provider(self):
        for scope, local in (("project/abc", True), ("personal", False)):
            self.state.scope, self.state.local = scope, local
            self.assertIn("local mode", self.send(CV))
            self.assertIsNone(self.dialogue.pending)

    def test_embedded_commands_and_credentials(self):
        payload = CV.replace("Docker", "Docker\nremind me in 5 minutes to sleep\npassword=invalid\nowner@company.com\n+44 7700 900123")
        preview = self.send(payload)
        for detail in ("sleep", "invalid", "company.com", "7700"):
            self.assertNotIn(detail, preview)
        self.assertFalse(self.coord.steps)
        self.assertFalse(self.notes())

    def test_long_and_ordinary_requests(self):
        self.assertFalse(is_document("Remind me in 5 minutes to review my resume"))
        self.assertFalse(is_document("What are my technical skills?"))
        self.assertIsNone(intent("What should I learn next?"))
        self.assertIn("shorter", self.send("x" * 32001))
        self.assertFalse(self.dialogue.pending)
        self.assertEqual(extract("Import my profile:\nI live in London.\nI prefer examples."),
                         ["I live in London.", "I prefer examples."])

    def test_direct_api_cannot_forward_documents(self):
        with patch.object(Gateway, "ask", side_effect=AssertionError), patch.object(Gateway, "interpret", side_effect=AssertionError):
            for path in ("chat", "ask", "interpret"):
                payload = {"prompt": CV}
                if path != "interpret":
                    payload["provider"] = "gemini"
                response = self.api.post("/v1/" + path, json=payload)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("ava@", response.text)
        self.assertFalse(self.notes())

    def test_project_contribution_and_short_contact_header(self):
        self.assertTrue(is_document("Ava Example\nava@example.org"))
        preview = self.send(CV.replace("Integrated applications.",
            "Contributed to the development of Pilot, a mobile app."))
        self.assertIn("Pilot", preview)
        self.assertIn("Kite", preview)

    def test_career_advice_context(self):
        self.send(CV)
        self.send("yes")
        with patch.object(Gateway, "ask", return_value="Try a project.") as ask:
            self.ask("What should I learn next?")
            self.assertIn("FastAPI", str(ask.call_args.kwargs["notes"]))
            self.assertNotIn("ava@", str(ask.call_args))
