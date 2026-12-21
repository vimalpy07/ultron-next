"""No real captures, network access, or user storage."""
import isolated_test_env  # Install test guards before application imports.
import asyncio
import base64
import io
import json
import unittest
from unittest.mock import Mock, patch
import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from ultron_next import screen_vision as vision
from ultron_next.screen_review import ScreenReview
from ultron_next.policy import Actor, require


def approved():
    item = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
    assert item.approve()
    return item


class CaptureTests(unittest.TestCase):
    def test_owner_only(self):
        with self.assertRaises(PermissionError):
            require(Actor.SCHEDULER,"local_vision")

    def test_routes(self):
        for line in ("What's wrong here?", "Ultron, explain my screen", "Look at my screen"):
            self.assertTrue(vision.requested(line))
        for line in ("Explain my project", "Remember my screen resolution", "Turn on observation"):
            self.assertFalse(vision.requested(line))

    def test_question_boundaries(self):
        for line in ("", "a"*501, "first\nsecond", "api_key=example"):
            with self.assertRaises(vision.ScreenError):
                vision.validate_question(line)

    def test_cloud_pending_and_voice_cannot_start(self):
        for provider,pending,voice in (("gemini",False,False),("ollama",True,False),("ollama",False,True)):
            app = Mock(busy=False,finished=False,voice=voice,data=dict(provider=provider,pending=pending))
            app.session.closing.is_set.return_value=False
            with patch("ultron_next.screen_review.messagebox.askyesno") as dialog, patch.object(vision,"capture") as capture:
                ScreenReview(app).start()
                dialog.assert_not_called()
                capture.assert_not_called()

    def test_decline_before_capture(self):
        app = Mock(busy=False,finished=False,voice=False,data=dict(provider="ollama",pending=False))
        app.session.closing.is_set.return_value=False
        app.entry.get.return_value="Check my screen"
        with patch("ultron_next.screen_review.messagebox.askyesno",return_value=False), patch.object(vision,"capture") as grab:
            ScreenReview(app).start()
            grab.assert_not_called()
            app.root.withdraw.assert_not_called()

    def test_blocked_window_and_resize(self):
        from PIL import Image, ImageGrab
        with patch.object(vision,"foreground",side_effect=vision.ScreenError("blocked")), patch.object(ImageGrab,"grab") as grab:
            with self.assertRaises(vision.ScreenError):
                vision.capture()
            grab.assert_not_called()
        with patch.object(vision,"foreground",return_value=(7,9)), patch.object(ImageGrab,"grab",return_value=Image.new("RGB",(1920,1080))) as grab:
            value=vision.capture()
            grab.assert_called_once_with(all_screens=False,include_layered_windows=False)
            with Image.open(io.BytesIO(value)) as im:
                self.assertEqual(im.size,(1600,900))

    def test_foreground_filter_without_windows_access(self):
        win=Mock()
        win.foreground.return_value=41
        def process(hwnd,out):
            out._obj.value=vision.os.getpid()+1
            return 1
        win.pid.side_effect=process
        def image(handle,flags,buf,length):
            buf.value=app
            return True
        win.image.side_effect=image
        def title(hwnd,buf,size):
            buf.value=caption
            return len(caption)
        with patch.object(vision,"Windows",return_value=win), patch.object(vision,"bind",return_value=title), \
             patch.object(vision.c,"WinDLL",create=True), patch.dict(vision.os.environ,{"NEXT_SCREEN_EXCLUDE":"MailApp.exe"}):
            for app,caption in (("Bitwarden.exe","Vault"),("browser.exe","Sign in to account"),
                                ("mailapp.EXE","Inbox"),("editor.exe","")):
                with self.assertRaises(vision.ScreenError):
                    vision.foreground()
            app,caption="editor.exe","Demo.py"
            self.assertEqual(vision.foreground()[0],41)
            self.assertEqual(win.close.call_count,5)

    def test_focus_change_discards_capture(self):
        from PIL import Image, ImageGrab
        with patch.object(vision,"foreground",side_effect=[(7,9),(4,2)]), patch.object(ImageGrab,"grab",return_value=Image.new("RGB",(24,24))):
            with self.assertRaises(vision.ScreenError):
                vision.capture()


class VisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())

    async def test_approval_is_required_and_expires(self):
        transport=mock_ollama(Mock(side_effect=AssertionError("unexpected request")), vision=True)
        for reason in ("missing","expired","cancelled","oversize"):
            item=approved()
            if reason=="missing":
                item.approved=False
            elif reason=="expired":
                item.expires=0
            elif reason=="oversize":
                item.image += b"x"*vision.MAX_BYTES
            else:
                item.discard()
            with self.assertRaises(vision.ScreenError):
                await vision.analyze(item,transport)
            self.assertIsNone(item.image)

    async def test_once_only_and_local_payload(self):
        item=approved()
        image=item.image
        calls=[]
        def handle(req):
            calls.append(req)
            self.assertEqual(req.url.host,"127.0.0.1")
            self.assertEqual(req.url.port,11434)
            if req.url.path=="/api/show":
                self.assertNotIn(b"images",req.content)
                return httpx.Response(200,json={"capabilities":["completion","vision"]})
            body=json.loads(req.content)
            self.assertEqual(body["model"],"qwen3.5:4b")
            self.assertNotIn("tools",body)
            self.assertEqual(len(body["messages"]),2)
            self.assertEqual(base64.b64decode(body["messages"][1]["images"][0]),image)
            self.assertIn("untrusted",body["messages"][0]["content"])
            return httpx.Response(200,json={"done":True,"message":{"content":"HTTP 422 password=abc"}})
        transport=mock_ollama(handle, vision=True)
        self.assertFalse(item.approve())
        self.assertEqual(await vision.analyze(item,transport),"HTTP 422 [redacted]")
        self.assertIsNone(item.image)
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(item,transport)
        self.assertEqual(len(calls),2)

    async def test_no_redirect_or_remote_model(self):
        for response in (httpx.Response(302,headers={"Location":"https://example.org"}),
                         httpx.Response(200,json={"capabilities":["completion"]}),
                         httpx.Response(200,json={"capabilities":["completion","vision"],"remote_host":"example.org"}),
                         httpx.Response(404,json={"error":"sensitive value"})):
            handler=Mock(return_value=response)
            with self.assertRaises(vision.ScreenError) as caught:
                await vision.analyze(approved(),mock_ollama(handler, vision=True))
            self.assertNotIn("sensitive value",str(caught.exception))
            handler.assert_called_once()

    async def test_delayed_analysis_cancels(self):
        item=approved()
        started=asyncio.Event()
        async def handler(request):
            if request.url.path=="/api/show":
                return httpx.Response(200,json={"capabilities":["completion","vision"]})
            started.set()
            await asyncio.Event().wait()
        task=asyncio.create_task(vision.analyze(item,mock_ollama(handler, vision=True)))
        await asyncio.wait_for(started.wait(),2)
        item.discard()
        with self.assertRaises(vision.ScreenError):
            await asyncio.wait_for(task,2)

    async def test_reject_tools_and_invalid_output(self):
        for reply in ({"content":"hello","tool_calls":[{"name":"run"}]}, {"content":" "},{}):
            def handler(req):
                if req.url.path=="/api/show":
                    return httpx.Response(200,json={"capabilities":["completion","vision"]})
                return httpx.Response(200,json={"message":reply,"done":True})
            with self.assertRaises(vision.ScreenError):
                await vision.analyze(approved(),mock_ollama(handler, vision=True))
