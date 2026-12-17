"""Desktop session tests with disposable SQLite and no live desktop or mic."""
import isolated_test_env  # Install test guards before application imports.
from queue import Empty
from threading import Thread
from time import monotonic
from unittest.mock import patch

import httpx

from start import CheckIns
from test_core import Isolated
from ultron_next.desktop_session import Session
from ultron_next.presentation import attach, write
from ultron_next.speech import Speech, VoiceExit
from ultron_next import windows_desktop


class Desktop(Isolated):
    def setUp(self):
        super().setUp()
        self.app = Session()
        self.api = self.client()
        self.checks = CheckIns()

    def launch(self):
        worker = Thread(target=self.app.serve, args=(self.api,), daemon=True)
        worker.start()
        def stop():
            self.app.close()
            worker.join(timeout=4)
            self.assertFalse(worker.is_alive())
        self.addCleanup(stop)
        return self.until("ready")

    def until(self, event):
        while True:
            try:
                key, value = self.app.events.get(timeout=4)
            except Empty:
                self.fail("Missing event " + event)
            if event == key:
                return value

    def test_keyboard_and_gui_share_approval(self):
        data = self.launch()
        self.assertFalse(data["observing"])
        self.app.inputs.put("Remember my favorite color is blue")
        pending = self.until("ready")
        self.assertGreater(pending["deadline"], monotonic())
        decision = ("decision",pending["deadline"],True)
        self.app.inputs.put(decision)
        self.app.inputs.put(decision)
        self.assertFalse(self.until("ready")["pending"])
        self.assertFalse(self.until("ready")["pending"])
        self.app.inputs.put(("list","personal"))
        self.assertEqual(len(self.until("notes")[1]),1)

    def test_previous_button_cannot_approve_current_request(self):
        self.launch()
        self.app.inputs.put("enable observation")
        data = self.until("ready")
        self.app.inputs.put(("decision",data["deadline"] - 1,True))
        self.assertFalse(self.until("ready")["observing"])
        self.app.inputs.put(("decision",data["deadline"],False))
        self.assertFalse(self.until("ready")["pending"])

    def test_memory_crud(self):
        self.launch()
        self.app.inputs.put(("add","personal","goal","Piano"))
        row = self.until("notes")[1][0]
        self.app.inputs.put(("edit","personal",row,"Guitar"))
        self.until("clear")
        note = self.until("notes")[1][0]
        self.assertEqual(note["text"], "Guitar")
        self.app.inputs.put(("forget","personal",note,""))
        self.until("clear")
        self.assertFalse(self.until("notes")[1])

    def test_old_note_cannot_overwrite_newer_version(self):
        def change(job):
            self.app.notebook(self.api, self.checks, job)
        change(("add","personal","goal","one"))
        note = self.until("notes")[1][0]
        change(("edit","personal",note,"two"))
        newer = self.until("notes")[1][0]
        for op in ("edit","forget"):
            with self.assertRaises(httpx.HTTPStatusError):
                change((op,"personal",dict(note, updated=newer["updated"]-1),"three"))
        change(("list","personal"))
        self.assertEqual(self.until("notes")[1][0]["text"], "two")

    def test_no_wrong_notebook(self):
        with self.assertRaises(ValueError):
            self.app.notebook(self.api,self.checks,("add","project/demo","fact","example"))

    def test_block_edit_during_approval(self):
        self.launch()
        self.app.inputs.put("Remember that piano is important")
        self.until("ready")
        self.app.inputs.put(("add","personal","goal","Guitar"))
        self.assertTrue(self.until("ready")["pending"])
        self.app.inputs.put(("list","personal"))
        self.assertFalse(self.until("notes")[1])

    def test_control_settings(self):
        self.launch()
        for cmd, field, value in [("/language tamil","language","tamil"),
                                  ("/style focused","style","focused"),
                                  ("pause","paused",True),("resume","paused",False),
                                  ("/project demo","scope","project/demo")]:
            self.app.inputs.put(cmd)
            self.assertEqual(self.until("ready")[field],value)

    def test_new_chat_clears_transcript(self):
        self.launch()
        self.app.inputs.put("start a new chat")
        data = self.until("ready")
        self.app.inputs.put(("decision",data["deadline"],True))
        self.assertIsNone(self.until("clear"))

    def test_voice_signals(self):
        self.app.interrupt.set()
        self.assertEqual(self.app.key()," ")
        self.assertEqual(self.app.key(),"")
        self.app.stop_voice.set()
        with self.assertRaises(VoiceExit):
            Speech(key=self.app.key).request("talk","en-US",1)

    def test_output_is_thread_local(self):
        self.app.started=True
        attach(self.app)
        try:
            with patch("builtins.print") as printer:
                worker=Thread(target=write,args=("console",))
                worker.start()
                worker.join()
                write("ULTRON [ollama]: UI only")
                printer.assert_called_once_with("console")
                self.assertEqual(self.until("reply"),"UI only")
        finally:
            attach(None)

    def test_exit_cancels_voice(self):
        self.app.close()
        self.assertEqual(self.app.key(),"\x1b")

    def test_optional_startup_is_never_automatic(self):
        with patch.object(windows_desktop, "startup") as change:
            self.launch()
            change.assert_not_called()
