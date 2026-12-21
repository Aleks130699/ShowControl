"""State feedback for MIDI volume controls and simple button LEDs."""
import threading
import time

VOLUME_ACTIONS = ("master", "standard", "effect", "background")
LED_ACTIONS = ("go", "stop")
PULSE_ACTIONS = ("script_next", "script_prev", "cue_next", "cue_prev", "midi_btn")


class MidiFeedback:
    def __init__(self):
        self._lock = threading.RLock()
        self._sent = {}
        self._recent = {}
        self._pulses = {}
        self._pending_pulses = set()
        self._config = None
        self._retry_at = 0.0
        self.error = ""

    def is_echo(self, status, d1, d2):
        with self._lock:
            now = time.monotonic()
            self._recent = {k: until for k, until in self._recent.items() if until > now}
            return (status, d1, d2) in self._recent

    def pulse(self, action):
        """Briefly light a momentary action; repeated presses extend the pulse."""
        if action in PULSE_ACTIONS:
            with self._lock:
                self._pending_pulses.add(action)

    def sync(self, cfg, engine, output):
        """Send changed volume/LED states at the caller's polling rate (normally 10 Hz)."""
        bindings = cfg.get("bindings") or {}
        actions = (*VOLUME_ACTIONS, *LED_ACTIONS, *PULSE_ACTIONS)
        signature = (cfg.get("enabled"), cfg.get("feedback_enabled"), cfg.get("feedback_port"),
                     tuple((a, tuple(sorted(bindings.get(a, {}).items()))) for a in actions))
        with self._lock:
            if signature != self._config:
                self._config = signature
                self._sent.clear()
                self._recent.clear()
                self._retry_at = 0.0
                self.error = ""
            if not cfg.get("enabled") or not cfg.get("feedback_enabled") or not cfg.get("feedback_port"):
                self._pending_pulses.clear()
                self._pulses.clear()
                return
            now = time.monotonic()
            if now < self._retry_at:
                return
            self._recent = {k: until for k, until in self._recent.items() if until > now}
            voices = engine.voices()
            playing = any(not v.finished for v in voices)
            # Generic MIDI LED convention: Note On velocity 127/0 or CC value 127/0.
            for action in (*LED_ACTIONS, *PULSE_ACTIONS):
                bind = bindings.get(action, {})
                kind = bind.get("kind")
                if kind not in ("note", "cc"):
                    continue
                if action in self._pending_pulses:
                    self._pulses[action] = now + 0.1
                    self._pending_pulses.discard(action)
                lit = playing if action in LED_ACTIONS else now < self._pulses.get(action, 0)
                state = 127 if lit else 0
                if self._sent.get(action) == state:
                    continue
                channel = bind.get("channel", 1) - 1
                number = bind.get("number", 0)
                packet = (0x90 | channel, number, state) if kind == "note" else (0xB0 | channel, number, state)
                self._recent[packet] = now + 0.5
                try:
                    output.send(*packet)
                except Exception as exc:
                    self.error = str(exc)
                    self._retry_at = now + 2.0
                    return
                self.error = ""
                self._sent[action] = state
            for action in VOLUME_ACTIONS:
                bind = bindings.get(action, {})
                kind = bind.get("kind")
                if kind not in ("cc", "pitch"):
                    continue
                if action == "master":
                    value, identity = engine.master.target, None
                else:
                    active = [v for v in voices if not v.finished and v.mode == action and hasattr(v, "gain_target")]
                    voice = active[-1] if active else None
                    # Report the effective track level, not only the mode fader multiplier.
                    value, identity = ((getattr(getattr(voice, "ramp", None), "value", 1.0) * voice.gain_target, voice.id)
                                       if voice else (0.0, None))
                maximum = 16383 if kind == "pitch" else 127
                low = max(0, min(maximum - 1, int(bind.get("min", 0))))
                high = max(low + 1, min(maximum, int(bind.get("max", maximum))))
                raw = low + round(max(0.0, min(1.0, value)) * (high - low))
                if self._sent.get(action) == (raw, identity):
                    continue
                channel = bind.get("channel", 1) - 1
                packet = ((0xE0 | channel, raw & 127, raw >> 7) if kind == "pitch"
                          else (0xB0 | channel, bind.get("number", 0), raw))
                self._recent[packet] = now + 0.5
                try:
                    output.send(*packet)
                except Exception as exc:
                    self.error = str(exc)
                    self._retry_at = now + 2.0
                    return
                self.error = ""
                self._sent[action] = (raw, identity)
