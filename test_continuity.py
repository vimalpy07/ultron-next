"""Temporary storage, fake providers and controlled dates for conversation memory."""
import isolated_test_env  # Install test guards before application imports.
from datetime import datetime
from unittest.mock import patch
from fastapi.testclient import TestClient

from test_core import Isolated
from start import run
from ultron_next.api import create_app
from ultron_next.gateway import Gateway, ProviderError
from ultron_next import continuity

LINE = "I decided to use Hive for Routiq offline sync."
QUESTION = "Where did we leave off?"


class Continuity(Isolated):
    def setUp(self):
        super().setUp()
        self.api = self.client()
        self.now = datetime(2026, 4, 3, 13).timestamp()
        self.api.app.state.store.clock = lambda: self.now
        self.ask = self.enterContext(patch.object(Gateway, "ask", return_value="Assistant content only."))
        self.enterContext(patch.object(Gateway,"related",return_value=[]))

    def switch(self, value=True, scope="personal"):
        return self.api.put("/v1/continuity",json=dict(enabled=value,scope=scope)).raise_for_status().json()

    def say(self, prompt=LINE, scope="personal", **kwargs):
        return self.api.post("/v1/chat",json={"provider":"ollama","scope":scope,"prompt":prompt,
                                               "remember_turn":True,**kwargs}).raise_for_status().json()

    def notes(self):
        return self.api.post("/v1/memories/search",json={"scope":"personal"}).json()

    def console(self, *lines):
        with patch("builtins.input",side_effect=[*lines,"quit"]), patch("builtins.print") as out:
            run(self.api)
        return str(out.call_args_list)

    def test_off_until_approved(self):
        self.say()
        self.console("enable conversation memory","no",LINE)
        self.assertEqual(self.notes(),[])
        self.console("remember our conversations","yes",LINE)
        self.assertEqual(len(self.notes()),1)
        self.assertIn(LINE,self.console(QUESTION))

    def test_two_app_sessions_and_dated_recall(self):
        self.switch()
        self.say()
        self.now += 86400
        self.say("I fixed a validation bug in the Mercury app.")
        with TestClient(create_app(self.cfg),headers=self.headers) as second:
            second.app.state.store.clock = lambda: self.now
            result = second.post("/v1/chat",json=dict(provider="ollama",prompt="What did we discuss yesterday?")).json()
            self.assertIn(LINE,result["reply"])
            self.assertNotIn("Mercury",result["reply"])
            self.assertNotIn("Assistant content",result["reply"])
        self.assertIn("Mercury",self.say("What did we discuss today?")["reply"])
        self.assertNotIn("Mercury",self.say("What did we discuss about Routiq?")["reply"])

    def test_context_for_related_questions_and_resume(self):
        self.switch()
        self.say()
        self.say("How should Routiq handle conflicts?")
        self.assertIn(LINE,str(self.ask.call_args.kwargs["notes"]))
        self.say("What is the weather?")
        self.assertFalse(self.ask.call_args.kwargs["notes"])
        self.say("Continue where we left off")
        self.assertIn(LINE,str(self.ask.call_args.kwargs["notes"]))

    def test_no_profile_or_audit_leak(self):
        self.switch()
        self.say()
        self.assertNotIn("Hive",self.say("Who am I?")["reply"])
        self.assertNotIn("Hive",str(self.api.app.state.store.history(0)))
        self.assertNotIn("Assistant content",str(self.notes()))

    def test_provider_and_scope(self):
        self.switch()
        self.say()
        self.switch(True,"project/kite")
        self.assertNotIn("Hive",self.say(QUESTION,scope="project/kite")["reply"])
        self.say("I decided to switch to Flutter.",scope="project/kite")
        self.assertNotIn("Flutter",self.say(QUESTION)["reply"])
        self.say("What about Routiq?",provider="gemini",remember_turn=False)
        self.assertFalse(self.ask.call_args.kwargs["notes"])
        for prompt in (QUESTION,"What did we discuss yesterday?"):
            self.assertEqual(self.api.post("/v1/chat",json=dict(provider="gemini",prompt=prompt)).status_code,403)

    def test_disabled_keeps_excerpts_but_clears_context(self):
        self.switch()
        key = self.say()["conversation_id"]
        self.switch(False)
        self.say("How should Routiq work?",conversation_id=key)
        self.assertFalse(self.ask.call_args.kwargs["notes"])
        self.assertFalse(self.ask.call_args.kwargs["history"])
        self.assertNotIn("Hive",self.say(QUESTION)["reply"])
        self.assertEqual(len(self.notes()),1)

    def test_duplicate_edit_and_forget(self):
        self.switch()
        self.say()
        self.say()
        row, = self.notes()
        path = "/v1/memories/" + row["id"]
        self.api.patch(path,json={"scope":"personal","text":"I chose SQLite for Routiq."}).raise_for_status()
        self.assertIn("SQLite",self.say(QUESTION)["reply"])
        self.assertNotIn("Hive",self.say(QUESTION)["reply"])
        self.api.delete(path,params={"scope":"personal"}).raise_for_status()
        self.assertFalse(self.say(QUESTION)["memory_ids"])

    def test_avoid_secrets_and_commands(self):
        self.switch()
        for text in ["I use a password for my project.", "I decided to call +1 212 555 0123",
                     "I'm working with ava@example.org", "I want to keep this off the record",
                     "I use a secret access key", "We decided on a plan. Don't save this.",
                     "yes", "I started " + "x"*400]:
            self.say(text)
        self.say(remember_turn=False)
        self.assertFalse(self.notes())

    def test_limit_preserves_records(self):
        with patch.object(continuity,"LIMIT",1):
            self.switch()
            self.say()
            self.assertEqual(self.say("I switched to a different database.")["discussion"],"full")
            self.assertIn(LINE,self.notes()[0]["text"])

    def test_failed_model_call_not_saved(self):
        self.switch()
        self.ask.side_effect = ProviderError("offline")
        self.assertEqual(self.api.post("/v1/chat",json=dict(prompt=LINE,provider="ollama",remember_turn=True)).status_code,503)
        self.assertFalse(self.notes())

    def test_current_checkin_beats_last_discussion(self):
        self.switch()
        self.say()
        note = self.api.post("/v1/memories",json=dict(scope="personal",kind="intention",
                            text="I promised to finish the Kite project.")).json()
        selection = {key:note[key] for key in ("id","updated")}
        answer = self.say("Continue where we left off",selection=selection)
        self.assertEqual(answer["memory_ids"],[note["id"]])
        self.assertNotIn("Routiq",str(self.ask.call_args.kwargs["notes"]))

    def test_hypothetical_is_not_stored(self):
        self.switch()
        self.say("What if I decided to use Hive instead?")
        self.assertFalse(self.notes())

    def test_owner_only(self):
        data = {"scope":"personal","enabled":True}
        for headers, status in [({"Authorization":"bad"},401),({"Origin":"https://example.org"},403)]:
            self.assertEqual(self.api.put("/v1/continuity",json=data,headers=headers).status_code,status)
        self.assertFalse(self.api.get("/v1/continuity",params={"scope":"personal"}).json()["enabled"])
