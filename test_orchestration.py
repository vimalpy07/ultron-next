"""Synthetic model, disposable database, real console and FastAPI requests."""
import isolated_test_env  # Install test guards before application imports.
from dataclasses import replace
import json
from unittest.mock import patch
import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence
from fastapi.testclient import TestClient

from start import CheckIns, run
from test_core import Isolated
from ultron_next.api import create_app
from ultron_next.gateway import Gateway
from ultron_next.interaction import Dialogue
from ultron_next.orchestration import Coordinator


def step(action, value, seconds=0):
    return dict(action=action, value=value, seconds=seconds)


class Plans(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())
        self.calls = []
        self.now = 0
        self.coordinator = Coordinator(lambda: self.now)
        self.dialogue = Dialogue()
        self.checks = CheckIns()
        self.output = self.enterContext(patch("builtins.print"))
        self.actions = [step("focus", "study", 900), step("reminder", "break", 900)]
        self.request = "I need to study for 15 minutes and remind me to take a break"

        def fake(request):
            body = json.loads(request.content)
            self.calls.append((request.url.host, body))
            reply = json.dumps({"steps": self.actions}) if "format" in body else "Take a short break"
            return httpx.Response(200, json={"done": True, "message": {"content": reply}})

        cfg = replace(self.cfg, ollama_model="qwen3.5:9b")
        gateway = Gateway(cfg, mock_ollama(fake))
        self.api = self.enterContext(TestClient(create_app(cfg, gateway), headers=self.headers))
        self.store = self.api.app.state.store

    def say(self, text):
        return self.coordinator.route(text, self.api, self.checks, self.dialogue)

    def pending(self):
        return self.store.diagnostics()["pending"]

    def test_proposal_is_read_only(self):
        result = self.api.post("/v1/interpret", json={"prompt": self.request})
        self.assertEqual(result.json()["steps"], self.actions)
        self.assertEqual(self.pending(), 0)
        host, body = self.calls[0]
        self.assertEqual(host, "127.0.0.1")
        self.assertEqual(len(body["messages"]), 2)
        self.assertEqual(body["format"]["additionalProperties"], False)

    def test_authorization(self):
        for headers, status in [({"Authorization": "bad"}, 401), ({"Origin":"https://example.org"}, 403)]:
            response = self.api.post("/v1/interpret", headers=headers, json={"prompt":"x"})
            self.assertEqual(response.status_code, status)
        self.assertFalse(self.calls)

    def test_bad_proposals(self):
        for actions in ([step("shell", "hi")], [step("focus", "unknown")], [step("style", "playful", 10)],
                        [step("language", "tamil") | {"approved": True}], [step("reminder","walk",-1)],
                        [step("focus","study",True)], [step("reminder","password=fictional",600)],
                        [step("focus","work"), step("focus","off")], self.actions * 2,
                        [step("remember", str(i)) for i in range(5)]):
            self.actions = actions
            response = self.api.post("/v1/interpret", json={"prompt": "x"})
            self.assertEqual(response.status_code, 502, actions)
            self.assertNotIn("fictional", response.text)

    def test_cancel_final_step(self):
        self.say(self.request)
        self.say("yes")
        self.say("no")
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.checks.context.focus, "off")
        self.assertFalse(self.coordinator.steps)

    def test_execution_once(self):
        self.say(self.request)
        self.say("yes")
        self.assertEqual(self.checks.context.focus, "off")
        self.say("yes")
        self.assertEqual(self.checks.context.focus, "study")
        self.assertEqual(self.pending(), 1)
        self.say("yes")
        self.assertEqual(self.pending(), 1)

    def test_tamil_and_tanglish(self):
        self.say("15 nimisham padikka poren, apram break edukka remind pannu")
        self.say("aama")
        self.say("\u0b86\u0bae\u0bcd")
        self.assertEqual(self.pending(), 1)
        self.actions = [step("focus", "meeting")]
        self.say("\u0bae\u0bc0\u0b9f\u0bcd\u0b9f\u0bbf\u0b99\u0bcd")
        self.say("vendam")
        self.assertEqual(self.checks.context.focus, "study")

    def test_ask_for_delay(self):
        self.actions = [step("reminder", "walk")]
        self.say("Remind me to walk")
        self.assertIn("How long", str(self.output.call_args))
        self.say("in 10 minutes")
        self.assertEqual(self.coordinator.steps[0].seconds, 600)
        self.assertEqual(self.pending(), 0)
        self.say("yes")
        self.assertEqual(self.pending(), 1)

    def test_two_missing_fields(self):
        self.actions = [step("reminder", "")]
        self.say("Set a reminder")
        self.say("about the project")
        self.say("5 nimisham")
        self.say("yes")
        self.assertEqual(self.pending(), 1)

    def test_expiry_and_scope(self):
        self.say(self.request)
        self.now = 91
        self.say("yes")
        self.assertFalse(self.coordinator.steps)
        self.say(self.request)
        self.checks.scope = "project/elsewhere"
        self.say("yes")
        self.assertFalse(self.coordinator.steps)
        self.assertEqual(self.pending(), 0)

    def test_topic_change(self):
        self.say(self.request)
        self.assertEqual(self.say("Hello there"), "Hello there")
        self.say("yes")
        self.assertFalse(self.coordinator.steps)
        self.assertEqual(self.pending(), 0)

    def test_never_plan_in_cloud(self):
        self.checks.local = False
        self.say(self.request)
        self.assertFalse(self.calls)

    def test_partial_failure_stops(self):
        self.actions = [step("style","focused"), step("remember","My goal is piano"), step("focus","work")]
        self.say(self.request)
        self.say("yes")
        self.say("yes")
        with patch.object(self.api, "post", side_effect=httpx.ReadTimeout("test")):
            self.say("yes")
        self.assertIn("unconfirmed", str(self.output.call_args))
        self.assertEqual(self.store.preferences()["style"], "focused")
        self.assertEqual(self.checks.context.focus, "off")
        self.assertFalse(self.coordinator.steps)

    def test_unsupported_rejects_whole_plan(self):
        self.actions.append(step("unsupported", ""))
        self.say(self.request)
        self.assertFalse(self.coordinator.steps)
        self.assertEqual(self.pending(), 0)

    def test_no_change_on_chat(self):
        self.actions = []
        line = "How do reminder systems work?"
        self.assertEqual(self.say(line), line)
        self.assertFalse(self.coordinator.steps)

    def test_advice_never_dispatched_as_command(self):
        self.actions = [step("remember","I prefer tea"), step("advice","/context on")]
        with patch("builtins.input", side_effect=["Remember I prefer tea and suggest a drink","yes","yes","quit"]), \
                patch("ultron_next.awareness.Windows") as windows:
            run(self.api)
        windows.assert_not_called()
        self.assertIn("/context on", self.calls[-1][1]["messages"][-1]["content"])
        notes = self.api.post("/v1/memories/search", json={"scope":"personal"}).json()
        self.assertEqual(notes[0]["text"], "I prefer tea")

    def test_existing_simple_command_keeps_fast_path(self):
        self.assertEqual(self.say("Ultron, I'm in a meeting."), "/focus meeting")
        self.assertFalse(self.calls)

    def test_private_prompt_stays_out_of_model(self):
        result = self.api.post("/v1/interpret", json={"prompt":"Remember password=example"})
        self.assertEqual(422, result.status_code)
        self.assertFalse(self.calls)

    def test_explicit_plan_without_keywords(self):
        self.actions = [step("focus", "work"), step("advice", "Help organize my evening")]
        self.say("Help me organize my evening")
        self.assertEqual(len(self.coordinator.steps), 2)
        self.assertEqual(self.checks.context.focus, "off")
