"""Synthetic memory and Windows backup checks. Every Store uses temporary SQLite."""
import isolated_test_env  # Install test guards before application imports.
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
import sqlite3
from unittest import skipUnless
from unittest.mock import patch

from test_core import Isolated
from ultron_next import backups, continuity
from ultron_next.gateway import Gateway
from ultron_next.memory import change


class Knowledge(Isolated):
    def setUp(self):
        super().setUp()
        self.api = self.client()
        self.store = self.api.app.state.store
        self.ask = self.enterContext(patch.object(Gateway,"ask",return_value="Reply"))
        self.related = self.enterContext(patch.object(Gateway,"related",return_value=[]))

    def save(self, text, scope="personal", kind="fact"):
        return change(self.store,scope,text=text,kind=kind)

    def explore(self, query=""):
        return self.api.post("/v1/memories/explore",json={"scope":"personal","query":query}).raise_for_status().json()

    def chat(self, prompt, **extra):
        return self.api.post("/v1/chat",json=dict(prompt=prompt,provider="ollama",**extra)).raise_for_status().json()

    def test_pin_is_scoped_and_persistent(self):
        first = self.save("Kite test notes")
        self.save("Kite project architecture")
        pin=dict(id=first["id"],updated=first["updated"],pinned=True)
        path="/v1/memories/pin"
        self.assertEqual(409,self.api.put(path,json=dict(pin,scope="project/kite")).status_code)
        pin["scope"]="personal"
        self.api.put(path,json=pin).raise_for_status()
        self.api.put(path,json=pin).raise_for_status()
        self.assertEqual(self.explore()[0]["id"],first["id"])
        self.assertEqual(self.chat("Kite")["memory_ids"][0],first["id"])
        self.assertFalse(self.chat("Unrelated")["memory_ids"])
        self.assertEqual(sum(e["kind"]=="memory.pin" for e in self.store.history(0)),1)
        change(self.store,"personal",key=first["id"],text="Edited")
        self.assertEqual(409,self.api.put(path,json=pin).status_code)

    def test_flag_ambiguity_without_rewriting(self):
        self.save("I live in London.")
        self.save("I live in Berlin.")
        self.save("Kite")
        self.save("Kite!")
        rows=self.explore()
        self.assertEqual(len(rows),4)
        self.assertEqual(sum(r["review"]=="Check home" for r in rows),2)
        self.assertEqual(sum(r["review"]=="Possible duplicate" for r in rows),2)
        self.assertFalse(self.chat("London")["memory_ids"])
        self.assertEqual(len(self.chat("Kite")["memory_ids"]),1)

    def test_people_no_cross_scope(self):
        self.save("Ria is my mentor.")
        self.save("Ria is my client.","project/demo")
        self.assertEqual(self.chat("Who is Ria?")["reply"],"Ria is your mentor.")
        self.assertIn("client",self.chat("Who is Ria?",scope="project/demo")["reply"])
        self.ask.assert_not_called()

    def test_timeline_and_episodes(self):
        self.save("Kite demo finished.",kind="experience")
        self.save("KiteX launch",kind="experience")
        self.save("Kite test pending","project/other")
        self.assertIn("Kite demo",self.chat("What did I do today?")["reply"])
        data=self.chat("Show the timeline for Kite")
        self.assertIn("demo finished",data["reply"])
        self.assertEqual(len(data["memory_ids"]),1)

    def test_search_includes_local_semantic_and_aliases(self):
        row=self.save("I enjoy piano.")
        self.assertEqual(self.explore("instrument")[0]["id"],row["id"])
        async def related(query, candidates):
            return candidates
        self.related.side_effect=related
        self.save("Other notebook","project/other")
        self.assertEqual(len(self.explore("hobby")),1)
        self.assertNotIn("Other notebook",str(self.related.call_args))

    def test_discussion_off_excludes_from_semantic_and_timeline(self):
        continuity.configure(self.store,"personal",True)
        continuity.save(self.store,"personal","Discussion — I built Kite.")
        continuity.configure(self.store,"personal",False)
        self.assertFalse(self.chat("Show the timeline for Kite")["memory_ids"])
        self.explore("other subject")
        self.related.assert_not_called()

    def test_no_unauthorized_access(self):
        for path in ("/v1/memories/explore","/v1/backups/create","/v1/backups/enable"):
            self.assertEqual(self.api.post(path,headers={"Authorization":"wrong"}).status_code,401)
            self.assertEqual(self.api.post(path,headers={"Origin":"https://example.org"}).status_code,403)


@skipUnless(os.name=="nt","Windows user protection")
class Backups(Isolated):
    def setUp(self):
        super().setUp()
        self.store=self.db()
        self.now=1767000000
        self.store.clock=lambda:self.now
        self.note=change(self.store,"personal",text="Fictional personal data",kind="fact")

    def files(self):
        return list(self.path.parent.glob("*.dpapi"))

    def test_roundtrip_and_corruption(self):
        result=backups.run(self.store)
        self.assertEqual(result["result"],"verified")
        data=self.files()[0].read_bytes()
        self.assertNotIn(b"Fictional personal data",data)
        self.assertEqual(result["sha256"],sha256(data).hexdigest())
        self.assertEqual(backups.verify(data,self.store.profile()["id"]),sha256(backups.protect(data,True)).digest())
        with self.assertRaises(OSError):
            backups.protect(data[:-12],True)
        with self.assertRaises(ValueError):
            backups.verify(data,"other-owner")
        with sqlite3.connect(":memory:") as temp:
            temp.deserialize(backups.protect(data,True))
            row=temp.execute("select id,text from next_memories").fetchone()
            self.assertEqual(row,(self.note["id"],self.note["text"]))

    def test_opt_in_concurrent_and_daily(self):
        self.assertEqual(backups.run(self.store,True)["result"],"waiting")
        self.assertFalse(self.files())
        backups.configure(self.store,True)
        with ThreadPoolExecutor(2) as workers:
            results=list(workers.map(lambda _:backups.run(self.store,True)["result"],range(2)))
        self.assertCountEqual(results,["waiting","verified"])
        self.now+=86400
        self.assertEqual(backups.run(self.store,True)["result"],"verified")
        backups.configure(self.store,False)
        self.now+=86400
        self.assertEqual(backups.run(self.store,True)["result"],"waiting")
        self.assertEqual(len(self.files()),2)

    def test_cap_no_overwrite_and_failure_closed(self):
        with patch.object(backups,"protect",side_effect=OSError):
            self.assertEqual(backups.run(self.store)["result"],"failed")
        self.assertFalse(self.files())
        with patch.object(backups,"CAP",1):
            backups.run(self.store)
            original=self.files()[0].read_bytes()
            self.assertEqual(backups.run(self.store)["result"],"full")
            self.assertEqual(self.files()[0].read_bytes(),original)

    def test_wal(self):
        with self.store.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        change(self.store,"personal",text="Second record",kind="fact")
        self.assertEqual(backups.run(self.store)["result"],"verified")
        with sqlite3.connect(":memory:") as temp:
            temp.deserialize(backups.protect(self.files()[0].read_bytes(),True))
            self.assertEqual(temp.execute("select count(*) from next_memories").fetchone()[0],2)
