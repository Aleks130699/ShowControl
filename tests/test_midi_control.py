"""Hardware-free tests for Pitch Wheel input and MIDI volume feedback."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import server
from midi_feedback import MidiFeedback
from audio_engine import Engine, Ramp


class MidiControlTests(unittest.TestCase):
    def setUp(self):
        self.cfg = server.clean_midi_input({"enabled": True, "feedback_enabled": True,
                                            "feedback_port": "Controller",
                                            "bindings": {"master": {"kind": "pitch", "channel": 2}}})
        self.engine = SimpleNamespace(master=SimpleNamespace(target=1.0), voices=lambda: [],
                                      fade_master=Mock(), set_mode_gain=Mock())
        self.output = Mock()
        self.app = {"settings": {"midi_input": self.cfg}, "midi_learn": None,
                    "midi_feedback": MidiFeedback(), "midi_action_event": threading.Event(),
                    "show": SimpleNamespace(engine=self.engine, midi=Mock())}

    def test_script_step_configuration(self):
        self.assertEqual(server.clean_midi_input({})["script_step"], "paragraph")
        for step in ("paragraph", "2", "3"):
            self.assertEqual(server.clean_midi_input({"script_step": step})["script_step"], step)
        for step in ("invalid", 2, None):
            self.assertEqual(server.clean_midi_input({"script_step": step})["script_step"], "paragraph")

    def test_track_volume_input_can_raise_cue_level(self):
        engine = Engine.__new__(Engine)
        voice = SimpleNamespace(finished=False, is_timer=False, mode="standard", base_volume=0.3,
                                gain_target=1.0, ramp=Ramp(0.3))
        engine._voices = [voice]
        engine._post = lambda cmd: cmd()
        engine.set_mode_gain("standard", 0.8)
        self.assertAlmostEqual(voice.ramp.value * voice.gain_target, 0.8)

        for lo, hi in ((0, 0), (1, 64), (127, 127)):
            server.midi_input_message(self.app, 0xE1, lo, hi)
            self.engine.fade_master.assert_called_with(((hi << 7) | lo) / 16383, 0.1)
        self.engine.fade_master.reset_mock()
        server.midi_input_message(self.app, 0xE0, 0, 0)
        self.engine.fade_master.assert_not_called()

    def test_pitch_learn(self):
        self.app["midi_learn"] = "background"
        with patch.object(server.shell, "save_settings") as save:
            server.midi_input_message(self.app, 0xE4, 3, 65)
            save.assert_called_once()
        self.assertEqual(self.cfg["bindings"]["background"], {"kind": "pitch", "channel": 5, "number": 0})
        self.assertIsNone(self.app["midi_learn"])
        self.engine.set_mode_gain.assert_not_called()

    def test_feedback_changes_and_echo(self):
        feedback = self.app["midi_feedback"]
        feedback.sync(self.cfg, self.engine, self.output)
        self.output.send.assert_any_call(0xE1, 127, 127)
        calls = self.output.send.call_count
        feedback.sync(self.cfg, self.engine, self.output)
        self.assertEqual(calls, self.output.send.call_count)
        server.midi_input_message(self.app, 0xE1, 127, 127)
        self.engine.fade_master.assert_not_called()
        self.engine.master.target = 0.0
        feedback.sync(self.cfg, self.engine, self.output)
        self.output.send.assert_called_with(0xE1, 0, 0)

    def test_new_voice_resets_feedback(self):
        feedback = self.app["midi_feedback"]
        voice = SimpleNamespace(id=1, mode="effect", finished=False, gain_target=0.25)
        self.engine.voices = lambda: [voice]
        feedback.sync(self.cfg, self.engine, self.output)
        self.output.send.assert_any_call(0xB0, 9, 32)
        voice.id, voice.gain_target = 2, 1.0
        feedback.sync(self.cfg, self.engine, self.output)
        self.output.send.assert_called_with(0xB0, 9, 127)

    def test_legacy_actions_migrate_to_cue_navigation(self):
        cfg = server.clean_midi_input({"bindings": {
            "mark_next": {"kind": "note", "channel": 2, "number": 44},
            "mark_prev": {"kind": "cc", "channel": 3, "number": 45}}})
        self.assertEqual(cfg["bindings"]["cue_next"], {"kind": "note", "channel": 2, "number": 44})
        self.assertEqual(cfg["bindings"]["cue_prev"], {"kind": "cc", "channel": 3, "number": 45})

    def test_cue_navigation_selects_neighboring_cue(self):
        show = SimpleNamespace(cursor=2, select=Mock(), engine=self.engine)
        self.app["show"] = show
        self.cfg["bindings"] = {
            "cue_next": {"kind": "note", "channel": 1, "number": 64},
            "cue_prev": {"kind": "note", "channel": 1, "number": 65}}
        server.midi_input_message(self.app, 0x90, 64, 100)
        show.select.assert_called_once_with(3)
        show.select.reset_mock()
        server.midi_input_message(self.app, 0x90, 65, 100)
        show.select.assert_called_once_with(1)

    def test_legacy_feedback_key_is_migrated_at_startup_mapping(self):
        raw = {"feedback_out": "Cue lights", "midi_outs": [{"name": "Cue lights", "port": "Physical controller"}]}
        cfg = server.clean_midi_input(raw)
        self.assertEqual(cfg["feedback_port"], "Physical controller")

    def test_play_and_stop_leds_follow_active_cues(self):
        feedback = self.app["midi_feedback"]
        self.cfg["bindings"].update({
            "go": {"kind": "note", "channel": 1, "number": 60},
            "stop": {"kind": "cc", "channel": 2, "number": 61},
        })
        voice = SimpleNamespace(id=1, finished=False, mode="standard", gain_target=1.0)
        self.engine.voices = lambda: [voice]
        feedback.sync(self.cfg, self.engine, self.output)
        self.output.send.assert_any_call(0x90, 60, 127)
        self.output.send.assert_any_call(0xB1, 61, 127)
        self.output.reset_mock()
        voice.finished = True
        feedback.sync(self.cfg, self.engine, self.output)
        self.output.send.assert_any_call(0x90, 60, 0)
        self.output.send.assert_any_call(0xB1, 61, 0)

    def test_momentary_led_pulse_and_timeout(self):
        feedback = self.app["midi_feedback"]
        self.app["show"] = SimpleNamespace(cursor=1, select=Mock(), engine=self.engine)
        self.cfg["bindings"] = {"cue_next": {"kind": "note", "channel": 1, "number": 64},
                                "midi_btn": {"kind": "cc", "channel": 2, "number": 66}}
        with patch("midi_feedback.time.monotonic", return_value=10.0):
            feedback.sync(self.cfg, self.engine, self.output)
            self.output.reset_mock()
            server.midi_input_message(self.app, 0x90, 64, 100)
            feedback.pulse("midi_btn")
            feedback.sync(self.cfg, self.engine, self.output)
            self.output.send.assert_any_call(0x90, 64, 127)
            self.output.send.assert_any_call(0xB1, 66, 127)
        self.output.reset_mock()
        with patch("midi_feedback.time.monotonic", return_value=10.09):
            feedback.sync(self.cfg, self.engine, self.output)
            self.output.send.assert_not_called()
        with patch("midi_feedback.time.monotonic", return_value=10.11):
            feedback.sync(self.cfg, self.engine, self.output)
            self.output.send.assert_any_call(0x90, 64, 0)
            self.output.send.assert_any_call(0xB1, 66, 0)

    def test_pulse_survives_delayed_sync(self):
        feedback = self.app["midi_feedback"]
        self.cfg["bindings"] = {"cue_next": {"kind": "note", "channel": 1, "number": 64}}
        feedback.pulse("cue_next")
        with patch("midi_feedback.time.monotonic", return_value=100.0):
            feedback.sync(self.cfg, self.engine, self.output)
            self.output.send.assert_any_call(0x90, 64, 127)
        with patch("midi_feedback.time.monotonic", return_value=100.11):
            feedback.sync(self.cfg, self.engine, self.output)
            self.output.send.assert_any_call(0x90, 64, 0)

    def test_repeated_button_presses_matching_feedback_are_not_filtered(self):
        show = SimpleNamespace(cursor=1, select=Mock(), engine=self.engine)
        self.app["show"] = show
        self.cfg["bindings"] = {"cue_next": {"kind": "note", "channel": 1, "number": 64}}
        feedback = self.app["midi_feedback"]
        with patch("midi_feedback.time.monotonic", return_value=10.0):
            server.midi_input_message(self.app, 0x90, 64, 127)
            feedback.sync(self.cfg, self.engine, self.output)
            server.midi_input_message(self.app, 0x90, 64, 127)
        self.assertEqual(show.select.call_count, 2)

    def test_script_navigation_is_queued_for_browser_step_logic(self):
        self.cfg["bindings"] = {"script_next": {"kind": "note", "channel": 1, "number": 62}}
        self.app["midi_script_moves"] = __import__("queue").Queue()
        self.app["show"] = SimpleNamespace(cursor=0, script_goto=Mock(), engine=self.engine)
        server.midi_input_message(self.app, 0x90, 62, 100)
        self.assertEqual(self.app["midi_script_moves"].get_nowait(), 1)
        self.app["show"].script_goto.assert_not_called()

    def test_disabled_feedback_and_error(self):
        feedback = self.app["midi_feedback"]
        feedback = self.app["midi_feedback"]
        self.cfg["feedback_enabled"] = False
        feedback.sync(self.cfg, self.engine, self.output)
        self.output.send.assert_not_called()
        self.cfg["feedback_enabled"] = True
        self.output.send.side_effect = RuntimeError("port unavailable")
        feedback.sync(self.cfg, self.engine, self.output)
        self.assertEqual(feedback.error, "port unavailable")


if __name__ == "__main__":
    unittest.main()
