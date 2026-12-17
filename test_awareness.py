"""Synthetic Windows signals only. Never inspect the developer's foreground app."""
import isolated_test_env  # Install test guards before application imports.
from datetime import datetime
import unittest
from unittest.mock import Mock, patch

from start import CheckIns, context_command, run
from test_core import Isolated
from ultron_next.awareness import Awareness, Sample, Windows, category
from ultron_next.memory import change

FREE = Sample("other", 25, True)


class Signals(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.reader = Mock(return_value=FREE)
        self.ctx = Awareness(self.reader, lambda: self.now)

    def update(self, sample=FREE):
        self.reader.return_value = sample
        self.ctx.refresh(force=True)
        return self.ctx.allows()

    def test_consent_and_purge(self):
        self.ctx.refresh(force=True)
        self.reader.assert_not_called()
        self.ctx.enable(True)
        self.assertFalse(self.ctx.allows())
        self.assertTrue(self.update())
        self.ctx.enable(False)
        self.assertIsNone(self.ctx.sample)
        self.assertIsNone(self.ctx.last)
        self.ctx.refresh()
        self.reader.assert_called_once()

    def test_fixed_categories_only(self):
        self.assertEqual(category(r"C:\private\Code.EXE"), "VS Code")
        self.assertEqual(category("Zoom.exe"), "possible meeting")
        self.assertEqual(category("MS-TEAMS.EXE"), "possible meeting")
        self.assertEqual(category("studio64.exe"), "editor")
        self.assertEqual(category("confidential.exe"), "other")

    def test_busy_signals(self):
        self.ctx.enable(True)
        for app in ("VS Code", "editor", "possible meeting"):
            self.assertFalse(self.update(Sample(app, 60, True)))
        self.assertFalse(self.update(Sample("other", 14, True)))
        self.assertTrue(self.update(Sample("other", 15, True)))
        self.assertFalse(self.update(Sample("skipped", 90, False)))

    def test_return_after_break(self):
        self.ctx.enable(True)
        self.assertFalse(self.update(Sample("skipped", 300, True)))
        self.assertFalse(self.update())
        self.now = 119
        self.assertFalse(self.update())
        self.now = 120
        self.assertTrue(self.update())
        self.now += 301
        self.assertFalse(self.update())

    def test_permission_failure(self):
        self.ctx.enable(True)
        self.assertTrue(self.update())
        self.reader.side_effect = PermissionError("private path")
        self.assertFalse(self.update())
        self.assertNotIn("private", self.ctx.describe())
        self.assertIsNone(self.ctx.sample)

    def test_sampling_interval(self):
        self.ctx.enable(True)
        self.ctx.refresh()
        self.now = 14
        self.ctx.refresh()
        self.reader.assert_called_once()
        self.now = 15
        self.ctx.refresh()
        self.assertEqual(self.reader.call_count, 2)

    def test_manual_focus_needs_no_windows_access(self):
        self.ctx.set_focus("study")
        self.now = 7200
        self.assertIn("120 min elapsed", self.ctx.describe())
        self.assertFalse(self.ctx.allows())
        self.ctx.set_focus("off")
        self.assertTrue(self.ctx.allows())
        self.reader.assert_not_called()

    def test_windows_busy_skips_app_lookup(self):
        fake = Mock()
        def notification(ptr):
            ptr._obj.value = 4
            return 0
        fake.notifications.side_effect = notification
        fake.tick.return_value = 20000
        self.assertFalse(Windows.sample(fake).available)
        fake.foreground.assert_not_called()

    def test_process_handle_closed_on_failure(self):
        fake = Mock()
        fake.image.return_value = False
        with self.assertRaises(OSError):
            Windows.app(fake, 123)
        fake.close.assert_called_once_with(fake.open.return_value)


class Integration(Isolated):
    def test_defer_preserves_offer_and_scope(self):
        api = self.client()
        db = api.app.state.store
        now = datetime(2026, 1, 5, 12).timestamp()
        db.clock = lambda: now
        change(db, "personal", text="Other", kind="unfinished")
        item = change(db, "project/demo", text="Lesson", kind="goal")
        now += 4000
        api.put("/v1/initiative", json={"action":"on"}).raise_for_status()
        checks = CheckIns()
        checks.scope = "project/demo"
        checks.context.reader = Mock(return_value=Sample("possible meeting", 25, True))
        checks.context.enable(True)
        checks.next_poll = 0
        checks.poll(api)
        self.assertIsNone(checks.selection)
        self.assertFalse(any(e["kind"] == "initiative.offered" for e in db.history(0)))
        checks.context.reader.return_value = FREE
        checks.next_poll = 0
        with patch("builtins.print"):
            checks.poll(api)
        self.assertEqual(checks.selection["id"], item["id"])
        self.assertNotIn("possible meeting", str(db.history(0)))

    def test_focus_and_manual_preview(self):
        checks, api = CheckIns(), Mock()
        api.post.return_value.raise_for_status.return_value.json.return_value = None
        checks.context.set_focus("meeting")
        checks.next_poll = 0
        checks.poll(api)
        api.post.assert_not_called()
        with patch("builtins.print"):
            checks.poll(api, preview=True)
        api.post.assert_called_once_with("/v1/initiative/check", json={"scope":"personal","preview":True})

    def test_no_cloud_sampling(self):
        checks = CheckIns()
        checks.local = False
        checks.context.reader = Mock()
        with patch("builtins.print"):
            context_command(checks, "/context", "on")
        checks.poll(Mock())
        self.assertFalse(checks.context.enabled)
        checks.context.reader.assert_not_called()

    def test_console_session(self):
        api = self.client()
        commands = ["/context on", "/focus study", "/status", "/context off", "/focus off", "quit"]
        with patch("ultron_next.awareness.Windows") as win, patch("builtins.input", side_effect=commands), \
                patch("builtins.print") as output:
            win.return_value.sample.return_value = FREE
            run(api)
        self.assertIn("Focus study", str(output.call_args_list))
        self.assertIn("observation off", str(output.call_args_list))
        self.assertFalse(any("context" in e["kind"] for e in api.app.state.store.history(0)))
