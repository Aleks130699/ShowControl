"""Tests for generic and legacy cue auto-follow scheduling."""
import os
import sys
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "app"))
from app.core import Show


class CoreFollowTests(unittest.TestCase):
    def make_show(self, cue):
        show = Show.__new__(Show)
        show.cues = [cue, {"id": "next", "type": "midi"}]
        show.cursor = 0
        show.lock = threading.RLock()
        show.types = {"midi": ({}, Mock(), True)}
        show._script_follow = Mock()
        show._safe_run = Mock(return_value=True)
        show._cancel_auto_follows = Mock()
        show._schedule_follow = Mock()
        return show

    def test_generic_instant_follow_uses_next_delay(self):
        cue = {"id": "first", "type": "midi", "on_finish": "next", "next_delay": 2.5,
               "follow": "none", "delay": 0.0}
        show = self.make_show(cue)
        show._launch(0)
        show._schedule_follow.assert_called_once_with("first", 2.5)

    def test_audio_delay_starts_at_fade_start_but_after_fade_uses_end(self):
        for when, expected in (("delay", "fade_start"), ("fade_start", "fade_start"), ("after_fade", "end")):
            with self.subTest(when=when):
                show = Show.__new__(Show)
                voice = Mock()
                show.engine = Mock()
                show.engine.load.return_value = "clip"
                show.engine.play.return_value = voice
                show.gen = 1
                show.active = []
                show.abs_file = lambda cue: cue["file"]
                cue = {"id": "first", "file": "track.wav", "type": "audio", "on_finish": "next",
                       "next_when": when, "next_delay": 2.0, "subs": []}
                Show._run_audio(show, cue, True)
                self.assertEqual(show.engine.play.call_args.kwargs["notify_at"], expected)
                self.assertEqual(show.engine.play.call_args.kwargs["meta"]["next_delay"], 2.0)

    def test_legacy_instant_follow_and_delay_are_preserved(self):
        cue = {"id": "first", "type": "midi", "on_finish": "stop", "next_delay": 99,
               "follow": "next", "delay": 1.25}
        show = self.make_show(cue)
        show._launch(0)
        show._schedule_follow.assert_called_once_with("first", 1.25)

    def test_zero_delay_generic_instant_follow_runs_next_immediately(self):
        cue = {"id": "first", "type": "midi", "on_finish": "next", "next_delay": 0}
        show = self.make_show(cue)
        show._launch(0)
        show._schedule_follow.assert_not_called()
        self.assertEqual(show.cursor, 2)
        self.assertEqual(show._safe_run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
