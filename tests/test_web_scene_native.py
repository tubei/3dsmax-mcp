"""Windows smoke test against a disposable, otherwise idle 3ds Max instance.

Set MAXMCP_TEST_MAX_PID to the process ID and run
uv run python -m unittest discover -s tests -p test_web_scene_native.py
"""
import base64
import json
import os
import unittest
from uuid import uuid4


@unittest.skipUnless(os.name == "nt" and os.environ.get("MAXMCP_TEST_MAX_PID"),
                     "requires a disposable Windows 3ds Max instance")
class WebSceneTest(unittest.TestCase):
    def test_large_query_includes_selected_object(self):
        from maxmcp.core.max_client import MaxClient, expect_pid

        pid = int(os.environ["MAXMCP_TEST_MAX_PID"])
        client = MaxClient()
        client.select_max_instance(pid)
        with expect_pid(pid):
            def call(command, payload):
                return json.loads(client.send_command(json.dumps(payload), cmd_type=command)["result"])

            binding = call("native:web_scene", {"action": "bind"})
            # This uses the trusted desktop entry to set up the fixture in one undo step.
            client.send_command(
                "(for i = 1 to 510 do box name:(uniqueName \"MCP Query Fixture\"); select objects[objects.count])",
                request_fields={"undo": "MCP Query Smoke Fixture"},
            )
            try:
                scene = call("native:web_scene", {"action": "query", "expected_epoch": binding["scene_epoch"],
                                                  "expected_instance": binding["instance_token"]})
                self.assertTrue(scene["truncated"])
                self.assertEqual(len(scene["nodes"]), 500)
                self.assertEqual(scene["selection"], [scene["nodes"][0]["handle"]])
                self.assertTrue(scene["nodes"][0]["name"].startswith("MCP Query Fixture"))
            finally:
                call("native:undo_last", {})

    def test_atomic_edit_and_receipt(self):
        from maxmcp.core.max_client import MaxBridgeError, MaxClient, _bridge_error_code, expect_pid

        pid = int(os.environ["MAXMCP_TEST_MAX_PID"])
        client = MaxClient()
        client.select_max_instance(pid)
        guard = {}

        def call(action, **kwargs):
            response = client.send_command(json.dumps({**guard, "action": action, **kwargs}),
                                           cmd_type="native:web_scene")
            return json.loads(response["result"])

        with expect_pid(pid):
            binding = call("bind")
            self.assertEqual(binding["process_id"], pid)
            guard.update(expected_instance=binding["instance_token"],
                         expected_epoch=binding["scene_epoch"])
            initial = call("query")["node_count"]
            new_box = {"op": "create_box", "name": f"Test Box {uuid4().hex}",
                       "size_mm": [1200, 600, 30], "position_mm": [0, 0, 720]}
            invalid_id = str(uuid4())
            with self.assertRaises(MaxBridgeError) as rejected:
                call("apply", operation_id=invalid_id,
                     operations=[new_box, {"op": "update_box", "handle": 0, "size_mm": [1, 1, 1]}])
            self.assertEqual(_bridge_error_code(rejected.exception), "WEB_REJECTED")
            self.assertEqual(call("query")["node_count"], initial)
            self.assertFalse(call("receipt", operation_id=invalid_id)["found"])

            create_id = str(uuid4())
            result = call("apply", operation_id=create_id, operations=[new_box])
            handle = result["handles"][0]
            try:
                self.assertEqual(call("receipt", operation_id=create_id)["result"], result)
                self.assertEqual(call("apply", operation_id=create_id, operations=[new_box]), result)
                with self.assertRaises(MaxBridgeError) as conflict:
                    call("apply", operation_id=create_id, operations=[{**new_box, "size_mm": [900, 600, 30]}])
                self.assertEqual(_bridge_error_code(conflict.exception), "WEB_REJECTED")
                self.assertEqual(call("query")["node_count"], initial + 1)
                with self.assertRaises(MaxBridgeError) as stale_scene:
                    call("query", expected_epoch=guard["expected_epoch"] + 1)
                self.assertEqual(_bridge_error_code(stale_scene.exception), "STALE_SCENE")
                with self.assertRaises(MaxBridgeError) as stale_apply:
                    call("apply", expected_epoch=guard["expected_epoch"] + 1,
                         operation_id=str(uuid4()), operations=[new_box])
                self.assertEqual(_bridge_error_code(stale_apply.exception), "WEB_REJECTED")
                with self.assertRaises(MaxBridgeError) as stale_instance:
                    call("query", expected_instance="wrong")
                self.assertEqual(_bridge_error_code(stale_instance.exception), "STALE_INSTANCE")
                change = {"op": "update_box", "handle": handle, "size_mm": [1600, 600, 30]}
                changed = call("apply", operation_id=str(uuid4()), operations=[change])
                try:
                    self.assertAlmostEqual(changed["nodes"][0]["size_mm"][0], 1600, places=2)
                finally:
                    client.send_command("{}", cmd_type="native:undo_last")
                restored = next(node for node in call("query")["nodes"] if node["handle"] == handle)
                self.assertAlmostEqual(restored["size_mm"][0], 1200, places=2)

                capture = call("capture")
                image = base64.b64decode(capture["png_base64"], validate=True)
                self.assertNotIn("file", capture)
                self.assertEqual(len(image), capture["size_bytes"])
                self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
            finally:
                client.send_command("{}", cmd_type="native:undo_last")
            self.assertEqual(call("query")["node_count"], initial)
