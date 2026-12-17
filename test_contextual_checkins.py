"""English check-in context and quiet-time regressions, temporary owner storage only."""
import isolated_test_env  # Install test guards before application imports.
from datetime import datetime
from unittest.mock import patch
from test_core import Isolated
from test_voice import Audio
from start import CheckIns, run
from ultron_next import initiative as ai, checkin_context as context
from ultron_next.gateway import Gateway
from ultron_next.memory import change
from ultron_next.voice import turn


class ContextTests(Isolated):
    def setUp(self):
        super().setUp()
        self.api = self.client()
        self.db_live = self.api.app.state.store
        self.now = datetime(2026, 3, 3, 13).timestamp()
        self.db_live.clock = lambda: self.now
        ai.configure(self.db_live, "on")
        ai.configure(self.db_live, "daily")

    def add(self, text="I promised to complete my AI agent project."):
        return change(self.db_live, "personal", text=text, kind="intention")

    def console(self, *lines):
        with patch("builtins.input", side_effect=[*lines,"quit"]), patch("builtins.print") as out:
            run(self.api)
        return str(out.call_args_list)

    def test_screenshot_no_greeting_after_deferral(self):
        note = self.add()
        text = self.console("/checkin","Could you check back with me tomorrow, please?")
        self.assertIn("your AI agent project coming along?", text)
        self.assertNotIn("I promised", text)
        self.assertIn("24 hours", text)
        reopened = self.db()
        reopened.clock = lambda: self.now
        for delay in (60, 86399):
            self.now = note["updated"] + delay
            self.assertIsNone(ai.check(reopened,"personal"))
            self.assertIsNone(ai.check(reopened,"personal",True))
        self.now += 1
        self.assertEqual(ai.check(reopened,"personal")["id"],note["id"])

    def test_no_automatic_greeting_while_typing_or_answering(self):
        checks = CheckIns()
        checks.next_poll = 0
        checks.drafting.set()
        checks.poll(self.api)
        checks.drafting.clear()
        checks.next_poll = 0
        checks.reply_until = float("inf")
        checks.poll(self.api)
        self.assertIsNotNone(ai.check(self.db_live,"personal"))

    def test_no_unsafe_status_guesses(self):
        for line in ["I didn't finish it", "Is it done?", "I finished another project",
                     "not done yet", "Don't ask me tomorrow", "skip this and delete my notes"]:
            self.assertNotIn(context.reply(line), {"done","tomorrow","skip"})
        self.assertEqual(context.reply("I've finally finished it!"), "done")
        self.assertEqual(context.reply("Please bring this up tomorrow instead"), "tomorrow")
        self.assertEqual(context.reply("I'm struggling with it"), "discuss")

    def test_expired_and_cleared_context(self):
        self.add()
        checks = CheckIns()
        with patch("builtins.print"):
            checks.poll(self.api, True)
        self.assertEqual(checks.interpret_reply("All done"),"done")
        checks.reply_until = 0
        self.assertIsNone(checks.interpret_reply("All done"))
        checks.clear_context()
        self.assertFalse(checks.selection)

    def test_matching_project_only(self):
        self.add("I promised to complete my Kite project.")
        change(self.db_live,"personal",kind="fact",text="Projects — Kite – Sync engine · Other – payroll.")
        change(self.db_live,"project/test",kind="fact",text="Projects — Kite – confidential.")
        with patch.object(Gateway,"ask",return_value="Try an example.") as ask:
            self.console("/checkin","I'm stuck with the first step.")
            notes = str(ask.call_args.kwargs["notes"])
            self.assertIn("Sync engine",notes)
            self.assertNotIn("payroll",notes)
            self.assertNotIn("confidential",notes)

    def test_model_can_choose_context_but_not_act(self):
        item = self.add()
        with patch.object(Gateway,"related",return_value=[item]), patch.object(Gateway,"ask",return_value="I finished this") as ask:
            self.console("/checkin","The login screen is blocking me.")
            self.assertEqual(ask.call_args.kwargs["notes"][0]["id"],item["id"])
        self.assertEqual(ai.check(self.db_live,"personal",True)["id"],item["id"])

    def test_unrelated_topic(self):
        self.add()
        with patch.object(Gateway,"related",return_value=[]), patch.object(Gateway,"ask",return_value="Blue.") as ask:
            self.console("/checkin","Why is the sky blue?")
            self.assertFalse(ask.call_args.kwargs["notes"])

    def test_time_preference_needs_approval(self):
        self.add()
        self.console("/checkin","Evenings work better for me","no")
        self.assertEqual(self.api.get("/v1/initiative").json()["period"],"anytime")
        self.console("/checkin","Evenings work better for me","yes")
        self.assertEqual(self.api.get("/v1/initiative").json()["period"],"evening")

    def test_daily_context_and_pause(self):
        with patch.object(Gateway,"ask",return_value="Okay.") as ask:
            self.console("/checkin","The slides for my presentation")
            self.assertIn("Good afternoon",ask.call_args.args[1])
        self.console("/checkin","Maybe later")
        self.assertIsNone(ai.check(self.db_live,"personal"))

    def test_voice_feedback_confirmation(self):
        item = self.add()
        checks = CheckIns()
        with patch("builtins.print"):
            checks.poll(self.api,True)
        for spoken in ("cancel plan","confirm step"):
            turn(self.api,checks,{},Audio(spoken),"It's already done.","english","balanced")
            self.assertEqual(bool(checks.selection),spoken=="cancel plan")
        self.assertIsNone(ai.check(self.db_live,"personal",True))
