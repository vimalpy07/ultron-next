"""Regression tests for Phase 14.8A.4 — Shared Screen Discussion."""
import isolated_test_env  # noqa: F401
from threading import Lock
from time import monotonic
import unittest
from unittest.mock import Mock, patch

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from test_voice import Audio
from ultron_next import screen_vision as vision, voice_screen
from ultron_next.desktop import Window
from ultron_next.desktop_session import Session
from ultron_next.screen_discussion import (
    FOLLOW_SECONDS,
    MAX_FIRST_CHARS,
    MAX_TOTAL_CONTEXT_CHARS,
    MAX_TURNS,
    ScreenDiscussion,
    is_follow_up,
)
from ultron_next.voice import run_voice


class ScreenDiscussionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())

    def test_lifecycle_and_300s_expiry(self):
        self.assertEqual(FOLLOW_SECONDS, 300)
        disc = ScreenDiscussion.start("personal", "Visible traceback", now=100.0)
        self.assertEqual(disc.expires, 400.0)
        self.assertTrue(disc.is_active("personal", "ollama", now=399.9))
        self.assertFalse(disc.is_active("personal", "ollama", now=400.0))
        self.assertFalse(disc.is_active("work", "ollama", now=150.0))
        self.assertFalse(disc.is_active("personal", "gemini", now=150.0))

    def test_retains_up_to_three_turns_within_total_budget(self):
        disc = ScreenDiscussion.start("personal", "A" * 2000, now=100.0)
        for i in range(1, 5):
            disc.record_followup(f"Question {i}?", f"Answer {i} " + ("x" * 200))
        self.assertEqual(len(disc.turns), MAX_TURNS)
        ctx = disc.context()
        self.assertLessEqual(len(ctx), MAX_TOTAL_CONTEXT_CHARS)
        self.assertNotIn("Question 1?", ctx)
        for i in (2, 3, 4):
            self.assertIn(f"Question {i}?", ctx)
            self.assertIn(f"Answer {i}", ctx)

        # Total character budget trims oldest turns even if fewer than 3.
        big = ScreenDiscussion.start("personal", "F" * MAX_FIRST_CHARS, now=100.0)
        big.record_followup("Q1?", "A" * 1000)
        big.record_followup("Q2?", "B" * 1000)
        self.assertLessEqual(len(big.context()), MAX_TOTAL_CONTEXT_CHARS)
        self.assertIn("Q2?", big.context())

    def test_unified_follow_up_recognition(self):
        for phrase in (
            "Why did they use async here?",
            "Explain more",
            "What does that mean?",
            "Say that again",
            "Give me another example",
        ):
            self.assertTrue(is_follow_up(phrase), phrase)
            self.assertTrue(vision.follow_question(phrase), phrase)
            self.assertEqual(voice_screen.route(phrase, True), "follow", phrase)

        for non_follow in ("Open Calculator", "What is Python?", "yes", "/checkin"):
            self.assertFalse(is_follow_up(non_follow), non_follow)
            self.assertIsNone(voice_screen.route(non_follow, True), non_follow)

    def test_cross_modal_sync_between_desktop_and_voice(self):
        session = Session()
        disc = ScreenDiscussion.start("personal", "Initial screen explanation", now=monotonic())
        session.sync_discussion(disc, provider="ollama")

        checks = Mock(local=True, scope="personal", lock=Lock())
        checks.due.is_set.return_value = checks.notice.is_set.return_value = False
        client = Mock()
        audio = Audio("hey ultron", "What does that mean?", "stop listening")

        with patch.object(session, "spoken_screen", return_value=("It means X.", True)) as handle, patch("builtins.print"):
            run_voice(client, checks, {}, "english", "balanced", audio, desktop=session)
        self.assertEqual([c.args[2] for c in handle.call_args_list], ["follow"])

        # Clearing discussion immediately stops voice follow-up routing.
        session.sync_discussion(None)
        audio2 = Audio("hey ultron", "What does that mean?", "stop listening")
        with patch.object(session, "spoken_screen") as handle2, \
             patch("ultron_next.voice.turn", return_value="Normal chat") as turn_mock, \
             patch("builtins.print"):
            run_voice(client, checks, {}, "english", "balanced", audio2, desktop=session)
        handle2.assert_not_called()
        turn_mock.assert_called_once()

        # Scope or provider mismatch also prevents follow-up routing.
        session.sync_discussion(disc, provider="gemini")
        self.assertFalse(session.has_discussion("personal", provider="ollama"))
        session.sync_discussion(disc, provider="ollama")
        self.assertFalse(session.has_discussion("work", provider="ollama"))

    def test_delayed_response_cannot_restore_cleared_or_stale_discussion(self):
        session = Session()
        fake = Mock(
            session=session,
            data={"scope": "personal", "provider": "ollama"},
            discussion=None,
            discussion_generation=0,
        )
        fake.screen.preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this")
        fake.screen.preview.generation = 0
        fake.screen.waiting = True
        fake.screen.comparing = False
        fake.remember_screen = lambda ans: Window.remember_screen(fake, ans)
        fake.end_follow = lambda: Window.end_follow(fake)

        # User clicks End while initial preview was in flight.
        Window.end_follow(fake)
        self.assertIsNone(fake.discussion)
        self.assertEqual(fake.discussion_generation, 1)
        self.assertFalse(session.has_discussion("personal"))

        # Delayed screen_reply from generation 0 must not restore discussion.
        Window.handle(fake, "screen_reply", "Stale screen answer")
        self.assertIsNone(fake.discussion)
        fake.say.assert_not_called()

        # Start a valid discussion, then send a FollowUp with mismatched discussion_id.
        fake.screen.preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this")
        fake.screen.preview.generation = fake.discussion_generation
        Window.handle(fake, "screen_reply", "Fresh answer")
        self.assertIsInstance(fake.discussion, ScreenDiscussion)
        self.assertTrue(session.has_discussion("personal"))

        stale_follow = vision.FollowUp("personal", monotonic() + 60, "old", "Why?", discussion_id="wrong-id")
        stale_follow.generation = fake.discussion_generation
        fake.screen.preview = stale_follow
        Window.handle(fake, "screen_reply", "Should be ignored")
        self.assertEqual(fake.discussion.turns, [])

        # Provider switch to gemini rejects delayed reply.
        fake.data["provider"] = "gemini"
        good_follow = vision.FollowUp(
            "personal", monotonic() + 60, fake.discussion.context(), "Why?",
            discussion_id=fake.discussion.discussion_id,
        )
        good_follow.generation = fake.discussion_generation
        fake.screen.preview = good_follow
        Window.handle(fake, "screen_reply", "Should be ignored on gemini")
        self.assertEqual(fake.discussion.turns, [])

        # Stale Comparison with mismatched discussion_id is rejected.
        fake.data["provider"] = "ollama"
        stale_cmp = vision.Comparison(
            b"\x89PNG\r\n\x1a\nsynthetic", "Check again",
            {"scope": "personal", "expires": monotonic() + 60, "first": "old", "discussion_id": "wrong-id"},
        )
        stale_cmp.current = "New screen"
        stale_cmp.generation = fake.discussion_generation
        fake.screen.preview = stale_cmp
        Window.handle(fake, "screen_reply", "Should not update")
        self.assertEqual(fake.discussion.turns, [])
        self.assertEqual(fake.discussion.first, "Fresh answer")

        # Scope change during in-flight initial Preview invalidates generation via ready().
        Window.end_follow(fake)
        inflight = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this")
        inflight.generation = fake.discussion_generation
        fake.screen.preview = inflight
        fake.data = {"scope": "personal", "provider": "ollama", "pending": False, "deadline": 0, "owner": "Example"}
        fake.notes = []
        fake.choices = {}
        fake.controls = {"Windows awareness": Mock(), "Proactive check-ins": Mock(), "Reminder delivery": Mock()}
        fake.footer = {"text": "Ready"}
        Window.ready(fake, {
            "scope": "work", "provider": "ollama", "pending": False,
            "deadline": 0, "owner": "Example", "focus": "off", "period": "off", "daily": False,
            "observing": False, "initiative": False, "paused": False, "continuity": False,
        })
        Window.handle(fake, "screen_reply", "Answer from old scope")
        self.assertIsNone(fake.discussion)

    def test_voice_to_text_continuity(self):
        session = Session()
        fake = Mock(
            session=session,
            data={"scope": "personal", "provider": "ollama"},
            discussion=None,
            discussion_generation=0,
        )
        fake.remember_screen = lambda ans: Window.remember_screen(fake, ans)
        fake.end_follow = lambda: Window.end_follow(fake)
        voice_preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        voice_preview.generation = fake.discussion_generation
        fake.screen.preview = voice_preview
        Window.handle(fake, "screen_reply", "TypeError on line 4")
        self.assertIsInstance(fake.discussion, ScreenDiscussion)
        self.assertTrue(session.has_discussion("personal"))

        # Follow-up typed in desktop sees the voice-originated discussion.
        fake.entry.get.return_value = "Why did line 4 fail?"
        fake.busy = False
        fake.screen.waiting = False
        fake.screen.allowed.return_value = True
        fake.submit.return_value = True
        Window.ask_follow(fake)
        self.assertIsInstance(fake.screen.preview, vision.FollowUp)
        self.assertIn("TypeError on line 4", fake.screen.preview.context)
        self.assertEqual(fake.screen.preview.discussion_id, fake.discussion.discussion_id)

    async def test_expired_context_never_reaches_model(self):
        calls = []
        expired = vision.FollowUp("personal", monotonic() - 1, "Secret screen text", "Why?")
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(expired, mock_ollama(lambda req: calls.append(req) or httpx.Response(200), vision=True))
        self.assertEqual(calls, [])
