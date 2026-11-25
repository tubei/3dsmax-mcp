import base64
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from maxmcp.web.operations import WebOperations, RejectedEdit


class Bridge:
    def __init__(self):
        self.token = "instance-11"
        self.epoch = 1
        self.writes = []
        self.receipts = {}
        self.lose_reply = False

    def __call__(self, pid, payload):
        action = payload["action"]
        if action == "bind":
            return dict(process_id=pid, instance_token=self.token, scene_epoch=self.epoch, scene_name="A.max")
        if (payload["expected_instance"], payload["expected_epoch"]) != (self.token, self.epoch):
            raise RejectedEdit("Scene changed")
        if action == "receipt":
            result = self.receipts.get(payload["operation_id"])
            return {"found": result is not None, "result": result}
        if action == "apply":
            self.writes.append(payload)
            result = {"objects": [{"handle": 11}]}
            self.receipts[payload["operation_id"]] = result
            if self.lose_reply:
                raise ConnectionError("reply lost")
            return result
        return {"nodes": []}


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "operations.sqlite"
        self.bridge = Bridge()
        self.op = self.client()
        self.binding = self.op.bind(42)["binding"]
        self.edits = [dict(op="create_box", name="Top", size_mm=[1200, 600, 30], position_mm=[0, 0, 720])]

    def client(self, owner="device1"):
        return WebOperations(owner, database=self.database, dispatch=self.bridge)

    def test_restart_or_refresh_returns_previous_result(self):
        first = self.op.apply(self.binding, "turn-1", self.edits)
        self.assertEqual(first["state"], "succeeded")
        self.assertEqual(self.client().apply(self.binding, "turn-1", self.edits), first)
        self.assertEqual(len(self.bridge.writes), 1)

    def test_id_cannot_be_reused_for_different_edits_or_binding(self):
        self.op.apply(self.binding, "turn-1", self.edits)
        new = self.op.bind(43)["binding"]
        for binding, edits in [(new, self.edits), (self.binding, [dict(self.edits[0], name="Leg")])]:
            with self.assertRaises(ValueError):
                self.op.apply(binding, "turn-1", edits)
        self.assertEqual(len(self.bridge.writes), 1)

    def test_devices_cannot_read_or_query_each_others_bindings(self):
        other = self.client("device2")
        with self.assertRaises(ValueError):
            other.query(self.binding)
        with self.assertRaises(ValueError):
            other.status(self.binding, "turn-1")

    def test_changed_scene_and_reused_pid_refuse_mutation(self):
        for token, epoch in [("instance-11", 2), ("another-process", 1)]:
            self.bridge.token, self.bridge.epoch = token, epoch
            reply = self.op.apply(self.binding, token, self.edits)
            self.assertEqual(reply["state"], "failed")
        self.assertEqual(self.bridge.writes, [])

    def test_lost_reply_recovers_receipt_without_redelivery(self):
        self.bridge.lose_reply = True
        result = self.op.apply(self.binding, "turn-1", self.edits)
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(self.client().status(self.binding, "turn-1")["state"], "succeeded")
        self.assertEqual(len(self.bridge.writes), 1)

    def test_unknown_with_no_receipt_stays_unknown(self):
        self.bridge.lose_reply = True
        self.op.apply(self.binding, "turn-1", self.edits)
        self.bridge.receipts.clear()
        self.assertEqual(self.client().apply(self.binding, "turn-1", self.edits)["state"], "unknown")
        self.assertEqual(len(self.bridge.writes), 1)

    def test_concurrent_duplicate_observes_reserved_operation(self):
        entered, finish = Event(), Event()
        def wait_for_max(pid, payload):
            entered.set()
            finish.wait(3)
            return self.bridge(pid, payload)
        self.op.dispatch = wait_for_max
        with ThreadPoolExecutor() as pool:
            future = pool.submit(self.op.apply, self.binding, "turn-1", self.edits)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.client().apply(self.binding, "turn-1", self.edits)["state"], "running")
            finally:
                finish.set()
            self.assertEqual(future.result()["state"], "succeeded")
        self.assertEqual(len(self.bridge.writes), 1)

    def test_abrupt_service_exit_leaves_operation_uncertain(self):
        def abort(*args):
            raise SystemExit
        self.op.dispatch = abort
        with self.assertRaises(SystemExit):
            self.op.apply(self.binding, "turn-1", self.edits)
        self.assertEqual(self.client().status(self.binding, "turn-1")["state"], "unknown")
        self.assertEqual(self.client().apply(self.binding, "turn-1", self.edits)["state"], "unknown")
        self.assertEqual(self.bridge.writes, [])

    def test_accepts_absolute_box_updates_and_refuses_untyped_commands(self):
        update = {"op": "update_box", "handle": 11, "size_mm": [1600, 600, 30]}
        self.assertEqual(self.op.apply(self.binding, "resize", [update])["state"], "succeeded")
        for bad in [dict(update, handle=True), dict(update, anything="script"), dict(update, size_mm=[0,1,1]),
                    dict(update, size_mm=[1, float("nan"), 2]), {"op":"run_python","code":"pass"}]:
            with self.assertRaises(ValueError, msg=str(bad)):
                self.op.apply(self.binding, "invalid", [bad])
        self.assertEqual(len(self.bridge.writes), 1)

    def test_failed_sqlite_write_after_commit_recovers_from_max(self):
        with patch.object(self.op, "_finish", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.op.apply(self.binding, "write", self.edits)
        self.assertEqual(self.client().status(self.binding, "write")["state"], "succeeded")
        self.assertEqual(len(self.bridge.writes), 1)

    def test_capture_embeds_png(self):
        png = bytes.fromhex("89504e470d0a1a0a")
        self.op.dispatch = lambda pid, payload: {"png_base64": base64.b64encode(png).decode()}
        self.assertEqual(self.op.capture(self.binding).data, png)
        self.op.dispatch = lambda pid, payload: {"file": "/unexpected"}
        with self.assertRaises(ValueError):
            self.op.capture(self.binding)
