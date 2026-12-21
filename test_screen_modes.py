"""Synthetic window and region checks. No real desktop or model access."""
import isolated_test_env  # Install test guards before application imports.
import asyncio
import base64
import io
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence
from PIL import Image, ImageGrab
from ultron_next import screen_vision as vision
from ultron_next.screen_review import ScreenReview


class ScreenModes(TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())

    def test_typed_routes(self):
        for text, expected in [
            ("Explain my active window", "window"),
            ("What's in this window?", "window"),
            ("Read the selected area", "region"),
            ("Look at this region", "region"),
            ("Explain my screen", "screen"),
            ("Explain my code", None),
        ]:
            self.assertEqual(vision.requested_mode(text),expected)

    def test_window_uses_checked_handle(self):
        image = Image.new("RGB",(350,220),"white")
        image.putpixel((10,10),(42,43,44))
        with patch.object(vision,"foreground",return_value=(138,12)) as fg, \
             patch.object(ImageGrab,"grab",return_value=image) as grab:
            result = vision.capture("window")
            grab.assert_called_once_with(window=138)
            self.assertEqual(fg.call_count,2)
            with Image.open(io.BytesIO(result)) as view:
                self.assertEqual(view.size,(350,220))

    def test_no_window_fallback(self):
        for error in [TypeError(),OSError()]:
            with patch.object(vision,"foreground",return_value=(7,9)), \
                 patch.object(ImageGrab,"grab",side_effect=error) as grab:
                with self.assertRaises(vision.ScreenError):
                    vision.capture("window")
                grab.assert_called_once_with(window=7)

    def test_blank_window_or_focus_change(self):
        for after in [(7,9),(8,9),(7,10)]:
            with patch.object(vision,"foreground",side_effect=[(7,9),after]), \
                 patch.object(ImageGrab,"grab",return_value=Image.new("RGB",(80,60))):
                with self.assertRaises(vision.ScreenError):
                    vision.capture("window")

    def test_blocked_or_unknown_mode_never_grabs(self):
        with patch.object(vision,"foreground",side_effect=vision.ScreenError("protected")), \
             patch.object(ImageGrab,"grab") as grab:
            for mode in ("unknown","window","region","screen"):
                with self.assertRaises(vision.ScreenError):
                    vision.grab_frame(mode)
            grab.assert_not_called()

    def test_scaling_and_reverse_drag(self):
        self.assertEqual(vision.selection_box((300,250),(100,50),(960,540),(1920,1080)),(200,100,600,500))
        self.assertEqual(vision.selection_box((-10,-10),(102,150),(100,100),(300,300)),(0,0,300,300))
        self.assertEqual(vision.selection_box((1,1),(21,21),(50,50),(75,75)),(2,2,31,31))

    def test_small_or_empty_drag_rejected(self):
        for end in [(0,0),(11,61),(-5,-1),(40,2)]:
            with self.assertRaises(vision.ScreenError):
                vision.selection_box((0,0),end,(80,80),(120,120))
        with self.assertRaises(vision.ScreenError):
            vision.capture("region")

    def make_review(self):
        app = Mock(busy=True,voice=False,finished=False,data={"provider":"ollama","pending":False})
        app.session.closing.is_set.return_value=False
        review = ScreenReview(app)
        review.mode="region"
        review.waiting=True
        review.source=Image.new("RGB",(2400,1200),"red")
        review.box=(800,300,1200,600)
        review.source.paste("green",review.box)
        review.selection_end=float("inf")
        return review

    def test_cancel_expiry_and_provider_change_release_frame(self):
        for reason in ("cancel","timeout","provider"):
            review = self.make_review()
            frame=review.source
            if reason=="cancel":
                review.cancel()
            else:
                if reason=="timeout":
                    review.selection_end=0
                else:
                    review.app.data["provider"]="gemini"
                review.crop("Question")
            self.assertIsNone(review.source)
            self.assertIsNone(review.preview)
            review.app.submit.assert_not_called()
            with self.assertRaises(ValueError):
                frame.getpixel((0,0))

    def test_only_cropped_pixels_reach_local_model(self):
        review=self.make_review()
        review.show=Mock()
        review.crop("Question")
        self.assertIsNone(review.source)
        self.assertIsNone(review.box)
        review.app.submit.assert_not_called()
        question,image=review.show.call_args.args
        preview=vision.Preview(image,question)
        self.assertTrue(preview.approve())
        seen=[]
        def handle(req):
            if req.url.path=="/api/show":
                return httpx.Response(200,json={"capabilities":["completion","vision"]})
            raw=base64.b64decode(json.loads(req.content)["messages"][1]["images"][0])
            with Image.open(io.BytesIO(raw)) as view:
                self.assertEqual(view.size,(400,300))
                self.assertEqual(view.getcolors(),[(120000,(0,128,0))])
            seen.append(raw==image)
            return httpx.Response(200,json={"done":True,"message":{"content":"Green"}})
        self.assertEqual(asyncio.run(vision.analyze(preview,mock_ollama(handle, vision=True))),"Green")
        self.assertEqual(seen,[True])
