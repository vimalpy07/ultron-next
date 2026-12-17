"""Phase 4 tests with a disposable owner database and a controllable local clock."""
import isolated_test_env  # Install test guards before application imports.
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event, Thread
from unittest.mock import patch

from test_core import Isolated
from start import CheckIns, listen, run
from ultron_next import initiative as ai
from ultron_next.memory import change


class Rules(Isolated):
    def setUp(self):
        super().setUp()
        self.store = self.db()
        self.now = datetime(2026, 1, 5, 12).timestamp()
        self.store.clock = lambda: self.now
        self.item = change(self.store, "personal", text="Piano", kind="unfinished")
        self.now += 3601

    def offer(self):
        return ai.check(self.store, "personal")

    def test_default_and_preview(self):
        self.assertIsNone(self.offer())
        self.assertEqual(ai.check(self.store, "personal", True)["id"], self.item["id"])
        self.assertFalse(any(e["kind"] == "initiative.offered" for e in self.store.history(0)))

    def test_quiet_hours(self):
        ai.configure(self.store, "on")
        for h in [21, 23, 7, 8]:
            self.now = datetime(2026, 1, 6 if h > 8 else 7, h).timestamp()
            self.assertEqual(bool(self.offer()), h == 8)

    def test_pause_and_off(self):
        ai.configure(self.store, "on")
        self.store.pause(True)
        self.assertIsNone(self.offer())
        self.store.pause(False)
        ai.configure(self.store, "off")
        self.assertIsNone(self.offer())

    def test_snooze(self):
        ai.configure(self.store, "on")
        ai.configure(self.store, "snooze")
        self.now += 3599
        self.assertIsNone(self.offer())
        self.now += 1
        self.assertTrue(self.offer())

    def test_priority_scope_and_global_cooldown(self):
        for kind in ["goal", "intention", "preference"]:
            change(self.store, "personal", text=kind, kind=kind)
        change(self.store, "project/demo", text="Project", kind="goal")
        self.now += 3600
        ai.configure(self.store, "on")
        self.assertEqual(self.offer()["kind"], "unfinished")
        self.assertIsNone(ai.check(self.store, "project/demo"))
        for kind in ["intention", "goal", None]:
            self.now += ai.DAY
            self.assertEqual((self.offer() or {}).get("kind"), kind)

    def test_no_duplicate_after_restart(self):
        ai.configure(self.store, "on")
        self.assertTrue(self.offer())
        self.store.close()
        self.store = self.db()
        self.store.clock = lambda: self.now
        self.now += ai.DAY
        self.assertIsNone(self.offer())
        change(self.store, "personal", key=self.item["id"], text="New topic")
        self.assertIsNone(self.offer())
        self.now += 3600
        self.assertEqual(self.offer()["text"], "New topic")

    def test_competing_windows(self):
        ai.configure(self.store, "on")
        with ThreadPoolExecutor(4) as workers:
            results = list(workers.map(lambda _: self.offer(), range(4)))
        self.assertEqual(sum(bool(r) for r in results), 1)
        self.assertNotIn("Piano", str(self.store.history(0)))


class Controls(Isolated):
    def setUp(self):
        super().setUp()
        self.api = self.client()
        self.db_live = self.api.app.state.store
        self.now = datetime(2026, 1, 5, 12).timestamp()
        self.db_live.clock = lambda: self.now
        self.note = change(self.db_live, "personal", text="Piano", kind="goal")
        self.now += 4000
        self.path = "/v1/initiative"

    def test_owner(self):
        self.assertEqual(401, self.api.put(self.path, json={"action":"on"},
                                           headers={"Authorization":"bad"}).status_code)
        self.assertEqual(403, self.api.post(self.path + "/check", json={"scope":"personal"},
                                            headers={"Origin":"https://example.org"}).status_code)

    def test_no_cloud_or_stale_selection(self):
        selection = {k:self.note[k] for k in ("id", "updated")}
        data = dict(provider="gemini", prompt="help", selection=selection)
        self.assertEqual(403, self.api.post("/v1/chat", json=data).status_code)
        data.update(provider="ollama", scope="project/other")
        self.assertEqual(409, self.api.post("/v1/chat", json=data).status_code)
        change(self.db_live, "personal", key=self.note["id"])
        data.update(scope="personal")
        self.assertEqual(409, self.api.post("/v1/chat", json=data).status_code)

    def test_real_listener_without_input(self):
        self.api.put(self.path, json={"action":"on"}).raise_for_status()
        checks = CheckIns()
        checks.next_poll = 0
        stop = Event()
        with patch("builtins.print", side_effect=lambda *a, **kw: stop.set()) as output:
            worker = Thread(target=listen, args=(self.api, stop, 0, checks))
            worker.start()
            try:
                self.assertTrue(stop.wait(4))
            finally:
                stop.set()
                worker.join(6)
            self.assertIn("Piano", str(output.call_args))
        self.assertEqual(checks.selection["id"], self.note["id"])

    def test_console_continue(self):
        async def fake(self, provider, prompt, **kwargs):
            return "Try " + kwargs["notes"][0]["text"]
        with patch("ultron_next.gateway.Gateway.ask", fake), patch("builtins.print") as output, \
             patch("builtins.input", side_effect=["/initiative on", "/checkin", "/continue", "quit"]):
            run(self.api)
        self.assertIn("Try Piano", str(output.call_args_list))
