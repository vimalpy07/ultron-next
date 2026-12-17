"""Phase 10 follow-up tests with synthetic time, notes and isolated databases."""
import isolated_test_env  # Install test guards before application imports.
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import patch

from start import run, CheckIns
from ultron_next.desktop_session import Session
from test_core import Isolated
from ultron_next import initiative as ai
from ultron_next.memory import change, recall
from ultron_next.store import Conflict


class FollowUps(Isolated):
    def setUp(self):
        super().setUp()
        self.api = self.client()
        self.store = self.api.app.state.store
        self.now = datetime(2026, 3, 3, 10).timestamp()
        self.store.clock = lambda: self.now
        ai.configure(self.store, "on")

    def add(self, text="Review the API"):
        item = change(self.store, "personal", text=text, kind="unfinished")
        self.now += 3601
        return item

    def check(self, preview=False):
        return ai.check(self.store, "personal", preview)

    def respond(self, note, action):
        return ai.feedback(self.store, "personal", note["id"], note["updated"], note["revision"], action)

    def console(self, *lines):
        with patch("builtins.input", side_effect=[*lines,"quit"]), patch("builtins.print") as out:
            run(self.api)
        return str(out.call_args_list)

    def test_starter_opt_in_and_time_window(self):
        self.assertIsNone(self.check())
        ai.configure(self.store, "daily")
        ai.configure(self.store, "evening")
        self.assertIsNone(self.check())
        self.now += 8 * 3600
        self.assertIsNone(ai.check(self.store, "project/test"))
        self.assertIn("evening", self.check()["question"])
        self.assertIsNone(self.check())
        self.now += ai.DAY
        ai.configure(self.store, "notes")
        self.assertIsNone(self.check())

    def test_starter_approval_and_disable(self):
        self.console("enable daily conversations", "no")
        self.assertIsNone(self.check())
        self.console("enable daily conversations", "yes", "check in with me in the morning")
        info = self.api.get("/v1/initiative").json()
        self.assertTrue(info["daily"])
        self.assertEqual(info["period"], "morning")
        self.console("stop checking in")
        self.assertIsNone(self.check())

    def test_natural_tomorrow_survives_restart(self):
        item = self.add()
        self.assertIn("24 hours", self.console("what did i leave unfinished", "Ask me tomorrow."))
        self.now += ai.DAY - 1
        self.assertIsNone(self.check())
        self.now += 1
        reopened = self.db()
        reopened.clock = lambda: self.now
        self.assertEqual(ai.check(reopened, "personal")["id"], item["id"])
        self.assertIsNone(self.check())

    def test_finished_keeps_memory(self):
        item = self.add()
        self.assertIn("Marked this follow-up finished", self.console("what did i leave unfinished","I finished this"))
        self.assertIsNone(self.check(True))
        self.assertIsNone(self.check())
        self.assertEqual(recall(self.store,"personal"),[item])
        with self.assertRaises(Conflict):
            ai.selected(self.store,"personal",item["id"],item["updated"])

    def test_skips_adapt_without_deleting(self):
        self.add("First")
        self.add("Second")
        self.add("Third")
        self.assertIn("skip this follow-up", self.console("what did i leave unfinished","skip this"))
        self.assertTrue(self.respond(self.check(True), "skip")["resting"])
        self.now += ai.DAY
        self.assertIsNone(self.check())
        self.now += ai.DAY
        self.assertEqual(self.check()["text"], "First")
        self.assertEqual(len(recall(self.store,"personal")),3)

    def test_priority_and_automatic_one_winner(self):
        ai.configure(self.store,"daily")
        self.add()
        self.respond(self.check(), "tomorrow")
        self.add("Newer")
        self.now += ai.DAY
        with ThreadPoolExecutor(3) as workers:
            offered = list(workers.map(lambda _: self.check(), range(3)))
        self.assertEqual([n["text"] for n in offered if n], ["Review the API"])

    def test_replayed_and_stale_answers(self):
        item = self.add()
        old = self.check(True)
        current = self.check()
        with self.assertRaises(Conflict):
            self.respond(old, "done")
        self.respond(current, "tomorrow")
        with self.assertRaises(Conflict):
            self.respond(current, "tomorrow")
        change(self.store, "personal", key=item["id"], text="Edited")
        with self.assertRaises(Conflict):
            self.respond(current, "done")
        self.assertEqual(self.check(True)["text"], "Edited")

    def test_feedback_protection(self):
        note = self.add()
        data = dict(scope="personal",id=note["id"],updated=note["updated"],revision=0,action="done")
        path = "/v1/initiative/feedback"
        for headers, expected in [({"Authorization":"bad"},401),({"Origin":"https://example.org"},403)]:
            self.assertEqual(self.api.post(path,json=data,headers=headers).status_code,expected)
        self.assertEqual(self.api.post(path,json=dict(data,scope="project/test")).status_code,409)
        self.assertEqual(self.api.post(path,json=dict(data,action="delete")).status_code,422)
        self.assertIsNotNone(self.check())

    def test_commitment_needs_confirmation(self):
        self.console("I promised to review the demo","no")
        self.assertFalse(recall(self.store,"personal"))
        self.console("I promised to review the demo","yes")
        self.assertEqual(self.check(True)["kind"],"intention")
        self.assertNotIn("review the demo",str(self.store.history(0)))

    def test_desktop_checkin_keeps_message_and_feedback(self):
        desktop = Session()
        desktop.started = True
        desktop.message("\nULTRON [unfinished] 'Review API: demo'\nSay 'ask me tomorrow'.")
        self.assertEqual(desktop.events.get_nowait(), ("checkin", "'Review API: demo'\nSay 'ask me tomorrow'."))
        desktop.message("\nULTRON [daily] Good morning. How are you?")
        self.assertEqual(desktop.events.get_nowait(), ("checkin", "Good morning. How are you?"))

    def test_daily_focus_and_cloud(self):
        ai.configure(self.store,"daily")
        checks = CheckIns()
        checks.next_poll = 0
        checks.context.set_focus("meeting")
        checks.poll(self.api)
        checks.context.set_focus("off")
        checks.local = False
        checks.next_poll = 0
        checks.poll(self.api)
        checks.local = True
        with patch("builtins.print") as out:
            checks.poll(self.api)
        self.assertIn("Good morning",str(out.call_args_list))
        self.assertIsNone(checks.selection)
