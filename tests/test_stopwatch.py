"""Проверки общего секундомера без запуска сервера и оборудования."""
import unittest
from unittest.mock import Mock, patch

import server


class StopwatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = {"show": Mock(), "stopwatch": {"elapsed": 0.0, "started": None},
                    "clients": set(), "cache": {"last": ""}}
        self.app["show"].state.return_value = {"t": "state"}

    async def test_shared_state_start_pause_resume_reset(self):
        with patch.object(server.time, "monotonic", return_value=10):
            await server.handle(self.app, {"op": "stopwatch", "action": "start"}, "control")
        with patch.object(server.time, "monotonic", return_value=15.5):
            self.assertEqual(server.panel_state(self.app)["stopwatch"], {"seconds": 5, "running": True})
            await server.handle(self.app, {"op": "stopwatch", "action": "pause"}, "control")
        with patch.object(server.time, "monotonic", return_value=100):
            self.assertEqual(server.panel_state(self.app)["stopwatch"], {"seconds": 5, "running": False})
            await server.handle(self.app, {"op": "stopwatch", "action": "start"}, "control")
        with patch.object(server.time, "monotonic", return_value=102):
            self.assertEqual(server.panel_state(self.app)["stopwatch"], {"seconds": 7, "running": True})
            await server.handle(self.app, {"op": "stopwatch", "action": "reset"}, "control")
        self.assertEqual(server.panel_state(self.app)["stopwatch"], {"seconds": 0, "running": False})

    async def test_view_cannot_control_stopwatch(self):
        with self.assertRaises(PermissionError):
            await server.handle(self.app, {"op": "stopwatch", "action": "start"}, "view")
        self.assertIsNone(self.app["stopwatch"]["started"])


if __name__ == "__main__":
    unittest.main()
