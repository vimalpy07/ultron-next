"""Profile answers, semantic recall, correction and scope tests on disposable data."""
import isolated_test_env  # Install test guards before application imports.
from dataclasses import replace
import json
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from start import run
from test_core import Isolated
from ultron_next.api import create_app
from ultron_next.gateway import Gateway
from ultron_next.personal import intent
from ultron_next.voice import turn
from start import CheckIns

PROFILE = ("My name is Ava. I'm a developer from India. I'm building Kite because I want a "
           "personal AI companion. I prefer learning through simple examples.")
QUESTION = "Tell me everything you know about me."


class ProfileTests(Isolated):
    def setUp(self):
        super().setUp()
        self.cfg = replace(self.cfg, owner="Ava")
        self.api = self.client()

    def ask(self, prompt=QUESTION, **kwargs):
        return self.api.post("/v1/chat", json=dict(provider="ollama",prompt=prompt, **kwargs)).raise_for_status().json()

    def save(self,text,scope="personal",kind="fact"):
        return self.api.post("/v1/memories", json=dict(scope=scope,text=text,kind=kind)).raise_for_status().json()

    def notes(self):
        return self.api.post("/v1/memories/search",json={"scope":"personal"}).json()

    def console(self,*messages):
        with patch("builtins.input",side_effect=[*messages,"quit"]),patch("builtins.print") as output:
            run(self.api)
        return str(output.call_args_list)

    def test_combined_owner_note(self):
        source = self.save("Ava is a developer from India building Kite, prefers learning through simple examples.", kind="preference")
        for question, reply in [
            ("What do I do for a living?", "You are a developer from India."),
            ("How do I prefer to learn?", "You prefer learning through simple examples."),
            ("What am I building?", "You're building Kite."),
        ]:
            data = self.ask(question)
            self.assertEqual(data["reply"], reply)
            self.assertEqual(data["memory_ids"], [source["id"]])
            self.assertIn(reply, self.ask()["reply"])
        self.assertEqual(self.notes(), [source])

    def test_joined_first_person_and_list(self):
        self.save("I'm an engineer and I prefer learning with diagrams, videos and examples.")
        self.assertEqual(self.ask("What do I do for a living?")["reply"], "You're an engineer.")
        self.assertEqual(self.ask("How do I prefer to learn?")["reply"],
                         "You prefer learning with diagrams, videos and examples.")

    def test_screenshot_legacy_note(self):
        source = self.save(PROFILE)
        data = self.ask()
        self.assertEqual(data["memory_ids"],[source["id"]])
        self.assertTrue(data["reply"].startswith("Your name is Ava."))
        for expected in ["You're a developer from India", "You're building Kite", "You prefer learning"]:
            self.assertIn(expected,data["reply"])
        self.assertNotIn("session",data["reply"])
        self.assertEqual(self.notes(),[source])

    def test_desktop_route_no_ids(self):
        with patch("ultron_next.gateway.Gateway.interpret",side_effect=AssertionError), \
             patch("ultron_next.gateway.Gateway.ask",side_effect=AssertionError):
            out=self.console(PROFILE+" Remember this about me.","yes",QUESTION)
        self.assertEqual(len(self.notes()),4)
        self.assertIn("developer from India",out)
        for row in self.notes():
            self.assertNotIn(row["id"],out)

    def test_paraphrases(self):
        self.save(PROFILE)
        for q in [QUESTION,"What do you know about me?","Who am I?", "Describe me.",
                  "Tell me everything about myself.", "Hey Ultron, who are you and what do you know about me?",
                  "Enna pathi unakku enna theriyum?", "என்னைப் பற்றி உனக்கு என்ன தெரியும்?", "நான் யார்?"]:
            with self.subTest(q=q):
                self.assertIn("Kite",self.ask(q)["reply"])

    def test_precise_answers(self):
        self.save(PROFILE)
        job=self.ask("What do I do for a living?")["reply"]
        self.assertIn("developer",job)
        self.assertNotIn("learning",job)
        learning=self.ask("How do I prefer to learn?")["reply"]
        self.assertIn("examples",learning)
        self.assertNotIn("developer",learning)

    def test_avoid_wrong_interception(self):
        for text in ["Describe me a new website","How do I learn Python?","What is my name in Morse code?",
                     "Write a story about me", "What is my city's weather?"]:
            self.assertIsNone(intent(text),text)

    def test_cloud_and_project_boundaries(self):
        self.save("I live in Chennai.")
        self.save("The codename is Raven.",scope="project/test")
        self.assertNotIn("Raven",self.ask()["reply"])
        data = self.ask(scope="project/test")
        self.assertNotIn("Chennai",data["reply"])
        self.assertIn("Raven",data["reply"])
        self.assertEqual(self.api.post("/v1/chat",json=dict(provider="gemini",prompt=QUESTION)).status_code,503)

    def test_empty_profile(self):
        data=self.ask()
        self.assertEqual(data["memory_ids"],[])
        self.assertIn("Ava",data["reply"])
        self.assertIn("don't have",data["reply"])

    def test_no_silent_conflict(self):
        self.save("I live in Delhi.")
        self.save("I live in Pune.")
        reply=self.ask("Where do I live?")["reply"]
        self.assertIn("disagree",reply)
        self.assertNotIn("You live in",reply)

    def test_approved_correction_preserves_other_facts(self):
        row=self.save("I live in Pune. I like chess.")
        self.console("Actually, I live in Delhi.","no")
        self.assertEqual([row],self.notes())
        self.console("Actually, I live in Delhi.","yes")
        self.assertEqual(self.notes()[0]["id"],row["id"])
        reply=self.ask()["reply"]
        self.assertIn("Delhi",reply)
        self.assertNotIn("Pune",reply)
        self.assertIn("chess",reply)

    def test_deleted_fact_disappears(self):
        row=self.save("I live in Pune.")
        key=self.ask()["conversation_id"]
        self.api.delete("/v1/memories/"+row["id"],params={"scope":"personal"}).raise_for_status()
        self.assertNotIn("Pune",self.ask(conversation_id=key)["reply"])

    def test_consent_and_duplicates(self):
        request=PROFILE+" Remember this about me."
        self.console(request,"no")
        self.assertFalse(self.notes())
        self.console(request,"yes",request)
        self.assertEqual(len(self.notes()),4)
        self.assertNotIn("Kite",self.api.get("/v1/events").text)

    def test_group_rejects_secret(self):
        self.console("My name is Ava. My password is example. Remember this about me.")
        self.assertFalse(self.notes())

    def test_group_guards(self):
        path="/v1/memories/group"
        entry=dict(scope="personal",kind="fact",text="a")
        self.assertEqual(401,self.api.post(path,json={"entries":[entry]},headers={"Authorization":"bad"}).status_code)
        for group in [[entry,dict(entry,scope="project/test")],[entry]*9,[],[entry,dict(entry,text="password=sample")]]:
            self.assertEqual(422,self.api.post(path,json={"entries":group}).status_code)
        self.assertFalse(self.notes())

    def test_group_rollback(self):
        entry=dict(scope="personal",kind="fact",text="a")
        response=self.api.post("/v1/memories/group",json={"entries":[entry,dict(entry,kind="goal")]})
        self.assertEqual(response.status_code,409)
        self.assertFalse(self.notes())

    def test_voice_profile(self):
        self.save(PROFILE)
        reply=turn(self.api,CheckIns(),{},None,QUESTION,"english","balanced")
        self.assertIn("Kite",reply)

    def test_over_four_notes(self):
        for i in range(7):
            self.save(f"Sample {i}")
        self.assertEqual(7,len(self.ask()["memory_ids"]))

    def test_third_person(self):
        self.save("Ava prefers short lessons.")
        self.assertIn("You prefer short lessons.",self.ask()["reply"])


class Restart(Isolated):
    def test_saved_profile_across_fresh_apps(self):
        with TestClient(create_app(self.cfg),headers=self.headers) as api:
            with patch("builtins.input",side_effect=[PROFILE+" Remember this about me.","yes","quit"]),patch("builtins.print"):
                run(api)
        with TestClient(create_app(self.cfg),headers=self.headers) as api:
            reply=api.post("/v1/chat",json={"provider":"ollama","prompt":QUESTION}).json()
            self.assertEqual(len(reply["memory_ids"]),4)
            self.assertIn("Kite",reply["reply"])


class Ranking(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())
        self.calls=[]
        self.matches=[0]
        def fake(req):
            body=json.loads(req.content)
            self.calls.append((req.url.host,body))
            if "format" in body:
                answer=json.dumps({"matches":self.matches})
            else:
                answer="reply"
            return httpx.Response(200, json={"done": True, "message": {"content": answer},
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "cloud"}]}}]})
        cfg=replace(self.cfg,ollama_model="test:local",cloud=True,gemini_key="fake",gemini_model="test")
        self.api=self.enterContext(TestClient(create_app(cfg,Gateway(cfg,mock_ollama(fake))),headers=self.headers))
        for scope,text in [("personal","I practise violin."),("project/demo","private project")]:
            self.api.post("/v1/memories",json=dict(scope=scope,kind="fact",text=text)).raise_for_status()

    def ask(self,provider="ollama"):
        return self.api.post("/v1/chat",json=dict(provider=provider,prompt="Which instrument is my hobby?")).json()

    def test_semantic_selection(self):
        self.assertEqual(len(self.ask()["memory_ids"]),1)
        self.assertIn("violin",str(self.calls[-1]))
        self.assertNotIn("private project",str(self.calls))
        self.assertEqual(["127.0.0.1"]*2,[host for host,_ in self.calls])

    def test_invalid_references(self):
        for self.matches in [[-1],[4],[True],["0"],[0,0,0,0]]:
            self.assertFalse(self.ask()["memory_ids"])
            self.assertNotIn("violin",str(self.calls[-1]))

    def test_cloud_never_sees_notes(self):
        self.assertFalse(self.ask("gemini")["memory_ids"])
        self.assertNotIn("violin",str(self.calls))
        self.assertEqual(1,len(self.calls))
