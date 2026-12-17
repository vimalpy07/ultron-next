"""Phase 6. Disposable notes, local HTTP and synthetic owner input."""
import isolated_test_env  # Install test guards before application imports.
import os
from unittest.mock import patch
from start import CheckIns, run
from test_core import Isolated
from ultron_next.interaction import Dialogue
from ultron_next.memory import change


class Natural(Isolated):
    def setUp(self):
        super().setUp()
        self.api = self.client()
        self.db_live = self.api.app.state.store
        self.checks = CheckIns()
        self.now = 0
        self.dialogue = Dialogue(lambda: self.now)
        self.out = self.enterContext(patch("builtins.print"))

    def say(self, text):
        return self.dialogue.route(text, self.api, self.checks)

    def console(self, *messages):
        with patch("builtins.input", side_effect=[*messages, "quit"]):
            run(self.api)

    def notes(self):
        return self.api.post("/v1/memories/search", json={"scope":"personal"}).json()

    def test_questions_and_quotes(self):
        for line in ("I'm studying?", "Can I say 'I am studying'?", '"enable observation"',
                     "Explain what happens if I say I'm free now", "I am studying Python, can you help?"):
            self.assertEqual(self.say(line), line)
        self.assertIsNone(self.dialogue.pending)

    def test_focus(self):
        self.assertEqual(self.say("Ultron, I'm in a meeting."), "/focus meeting")
        self.assertEqual(self.say("I'm free now!"), "/focus off")
        self.assertEqual(self.say("I am going to study now"), "/focus study")

    def test_timed_focus(self):
        self.checks.context.clock = lambda: self.now
        self.say("I'm studying for 30 minutes")
        self.now = 1799
        self.assertFalse(self.checks.context.allows())
        self.now += 1
        self.assertTrue(self.checks.context.allows())

    def test_expiry(self):
        self.say("You can observe my work activity")
        self.now = 90
        self.assertIsNone(self.say("yes"))
        self.assertFalse(self.checks.context.enabled)

    def test_cancel_and_change_topic(self):
        self.say("Enable observation")
        self.assertIsNone(self.say("no"))
        self.say("Enable observation")
        self.assertEqual(self.say("How are you?"), "How are you?")
        self.assertEqual(self.say("yes"), "yes")

    def test_confirmation_scope(self):
        self.say("I like pie")
        self.checks.scope = "project/other"
        self.assertIsNone(self.say("yes"))

    def test_observation(self):
        with patch("ultron_next.awareness.Windows") as probe:
            self.console("Enable observation", "no")
            probe.assert_not_called()
            from ultron_next.awareness import Sample
            probe.return_value.sample.return_value = Sample("other", 20, True)
            self.console("Enable observation", "yes", "Stop observing")
            probe.assert_called()

    def test_memory_conversation(self):
        self.console("I like simple explanations.", "yes", "I prefer blue", "no",
                     "What do you remember about me?")
        self.assertEqual([n["kind"] for n in self.notes()], ["preference"])
        self.console("Forget what I told you about explanations", "no")
        self.assertEqual(len(self.notes()), 1)
        self.console("Forget my note about simple explanations", "yes")
        self.assertFalse(self.notes())

    def test_changed_note_protected(self):
        row = change(self.db_live, "personal", text="learn piano", kind="goal")
        self.say("forget piano")
        self.db_live.clock = lambda: row["updated"] + 10
        change(self.db_live, "personal", key=row["id"], text="learn guitar")
        self.say("yes")
        self.assertEqual(self.notes()[0]["text"], "learn guitar")

    def test_multiple_notes(self):
        for text in ("piano songs", "piano class"):
            change(self.db_live, "personal", text=text, kind="goal")
        self.say("forget piano")
        self.assertIsNone(self.dialogue.pending)
        self.assertEqual(len(self.notes()), 2)

    def test_preferences_restart(self):
        self.console("Please speak in Tamil", "Be concise")
        with patch.dict(os.environ):
            os.environ.pop("NEXT_STYLE", None)
            os.environ.pop("NEXT_LANGUAGE", None)
            with patch("builtins.input", side_effect=["Show my settings", "quit"]):
                run(self.client())
        self.assertIn("tamil", str(self.out.call_args_list[-2]))
        self.assertIn("focused", str(self.out.call_args_list[-2]))

    def test_settings_authorization(self):
        self.assertEqual(401, self.api.patch("/v1/preferences", headers={"Authorization":"x"},
                                             json={"style":"focused"}).status_code)
        for body in ({"provider":"gemini"}, {"language":"unknown"}, {"observation":True}):
            self.assertEqual(422, self.api.patch("/v1/preferences", json=body).status_code)

    def test_reminder(self):
        self.console("Remind me in 5 minutes to stretch", "yes")
        self.assertEqual(self.db_live.diagnostics()["pending"], 1)
        self.console("Remind me tomorrow", "Remind me in 1 hour to eat", "no")
        self.assertEqual(self.db_live.diagnostics()["pending"], 1)

    def test_skip_sensitive(self):
        self.assertIsNone(self.say("Remember my password is example123"))
        self.assertIsNone(self.dialogue.pending)
        self.assertNotIn("example123", str(self.out.call_args_list))

    def test_check_ins(self):
        self.console("Feel free to remind me about important things.", "yes")
        self.assertTrue(self.api.get("/v1/initiative").json()["enabled"])
        self.console("Stop checking in")
        self.assertFalse(self.api.get("/v1/initiative").json()["enabled"])
