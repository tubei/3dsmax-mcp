import json
import socket
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from maxmcp.web import lifecycle


class LifecycleTests(unittest.TestCase):
    def test_live_max_requires_same_process_creation_time(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            (state / "max-10.json").write_text(json.dumps({"pid": 10, "started": 123}))
            (state / "max-11.json").write_text(json.dumps({"pid": 11, "started": 234}))
            (state / "max-12.json").write_text("partial")
            with patch.object(lifecycle, "process_gone", side_effect=lambda pid, started: pid != 10):
                self.assertEqual(lifecycle.live_max_pids(state), [10])
            self.assertFalse((state / "max-11.json").exists())

    def test_loopback_port_conflict_raises_without_connecting(self):
        with socket.socket(socket.AF_INET) as existing:
            existing.bind(("127.0.0.1", 0))
            existing.listen()
            with self.assertRaises(OSError):
                lifecycle.bind_loopback(existing.getsockname()[1])

    def test_loopback_binding_uses_only_ipv4_loopback(self):
        with lifecycle.bind_loopback(0) as listener:
            self.assertEqual(listener.getsockname()[0], "127.0.0.1")
            self.assertEqual(listener.family, socket.AF_INET)

    def test_restart_registration_racing_with_service_shutdown(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            record = state / "service.json"
            config = state / "mcp_config.ini"
            config.write_text("[web]\nport = 18457\nallowed_origins = https://test.example\n")

            def serve(*, sockets, stop_requested):
                config.write_text("[web]\nport = 18458\nallowed_origins = https://test.example\n")
                with patch.object(lifecycle, "_service_lock", return_value=nullcontext(False)):
                    self.assertIn("127.0.0.1:18457/mcp", lifecycle._status(state))
                self.assertFalse(stop_requested())
                self.assertFalse(stop_requested())
                running = json.loads(record.read_text())
                self.assertEqual(running["status"], "running")
                self.assertEqual(running["port"], 18457)

            with (
                patch("maxmcp.web.config.runtime_directory", return_value=state / "web"),
                patch.object(lifecycle, "_runtime_directory", return_value=state),
                patch.object(lifecycle, "_service_lock", return_value=nullcontext(True)),
                patch.object(lifecycle, "bind_loopback", return_value=nullcontext()) as bind,
                patch.object(lifecycle, "live_max_pids", side_effect=[[10], [], [], [11]]),
                patch.object(lifecycle.time, "monotonic", side_effect=[1, 4]),
            ):
                self.assertEqual(lifecycle.run_service(serve), 0)
                bind.assert_called_once_with(18457)


if __name__ == "__main__":
    unittest.main()
