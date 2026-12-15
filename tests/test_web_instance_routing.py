"""Windows pipe and process doubles. Exercise the real routing and script entry points."""

import ctypes
import json
import os
import unittest
from unittest.mock import MagicMock, patch

with patch.object(ctypes, "WinDLL", getattr(ctypes, "WinDLL", MagicMock()), create=True):
    from maxmcp.core import max_client as mc
    from maxmcp.core.tool_response import envelope_exception, make_structured_tool


A, B = 1101, 2202
START = 134567890123456789


def pipe(pid):
    return rf"\\.\pipe\3dsmax-mcp-pid-{pid}"


class InstanceRoutingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MCP_MAX_PIPE="", MCP_MAX_PID=""))
        self.starts = {A: START, B: START + 1}
        self.peer = A
        self.sent = []
        self.kernel = self.enterContext(patch.object(mc, "_kernel32"))
        self.kernel.CreateFileW.return_value = 42
        self.kernel.GetNamedPipeServerProcessId.side_effect = self.server_pid
        self.kernel.WriteFile.side_effect = self.write
        self.enterContext(patch.object(mc, "process_start_time", side_effect=self.starts.get))

        def gone(pid, started=None):
            return pid not in self.starts or (started is not None and self.starts[pid] not in (None, started))

        self.enterContext(patch.object(mc, "process_gone", side_effect=gone))
        self.enterContext(patch.object(mc.MaxClient, "_live_instances", side_effect=lambda: [
            {"pipe": pipe(pid), "pid": pid, "updated": 1} for pid in self.starts]))
        self.enterContext(patch.object(mc.MaxClient, "_active_instance", return_value=None))
        self.windows = self.enterContext(patch.object(mc, "main_windows", return_value={}))
        self.reply = self.enterContext(patch.object(mc.MaxClient, "_await_response",
                                                    return_value=b'{"success":true,"result":"ok"}'))
        self.tcp = self.enterContext(patch.object(mc.MaxClient, "_send_via_tcp",
                                                  side_effect=AssertionError("unexpected TCP fallback")))
        self.client = mc.MaxClient()

    def server_pid(self, handle, out):
        if self.peer is None:
            return False
        out._obj.value = self.peer
        return True

    def write(self, handle, data, size, written, overlapped):
        self.sent.append((self.peer, json.loads(data)["command"]))
        written._obj.value = size
        return True

    def instance(self, pid):
        return next(i for i in self.client.list_max_instances()["instances"] if i["pid"] == pid)

    def test_list_selection_and_new_session(self):
        self.windows.return_value = {A: {"title": "scene", "minimized": False, "z": 0}, B: {"title": "scene", "minimized": False, "z": 1}}
        key = self.instance(A)["instance_key"]
        self.assertEqual(key, f"{A}-{START}")
        selected = self.client.select_max_instance(A, expected_instance_key=key)
        self.windows.return_value = {A: {"title": "copy", "minimized": False, "z": 1}, B: {"title": "scene", "minimized": False, "z": 0}}
        self.assertTrue(self.instance(A)["selected"])
        other = mc.MaxClient()
        self.assertEqual(other.select_max_instance(A, key)["instance_key"], key)
        other.select_max_instance(B)
        other.release_max_instance()
        self.assertEqual(self.client.get_selected_max_instance(), selected)
        self.client.send_command("scene")
        self.assertEqual(self.sent, [(A, "scene")])

    def test_stale_selection_does_not_replace_previous_binding(self):
        old = self.client.select_max_instance(B)
        key = self.instance(A)["instance_key"]
        self.starts[A] += 1
        for invalid in (key, "", "bogus"):
            with self.assertRaises(mc.MaxTargetMismatchError):
                self.client.select_max_instance(A, invalid)
            self.assertEqual(self.client.get_selected_max_instance(), old)
        self.assertNotEqual(self.client.select_max_instance(A)["instance_key"], key)

    def test_unknown_identity_cannot_be_selected(self):
        key = self.instance(A)["instance_key"]
        self.starts[A] = None
        self.assertFalse(self.instance(A)["selectable"])
        for expected in (None, key):
            with self.assertRaises(mc.MaxTargetMismatchError) as caught:
                self.client.select_max_instance(A, expected)
            self.assertEqual(caught.exception.details["reason"], "identity_unverified")
        self.assertIsNone(self.client.get_selected_max_instance()["target_pid"])

    def test_pid_reuse_after_binding(self):
        for supplied in (False, True):
            with self.subTest(supplied=supplied):
                original = self.instance(A)["instance_key"]
                client = mc.MaxClient()
                client.select_max_instance(A, original if supplied else None)
                client.send_command("before")
                self.sent.clear()
                self.starts[A] += 1
                current = client.get_selected_max_instance()
                self.assertFalse(current["available"])
                self.assertTrue(current["exited"])
                self.assertEqual(current["instance_key"], original)
                for kind in ("maxscript", "health"):
                    with self.assertRaises(mc.TargetUnavailable) as caught:
                        client.send_command("after", cmd_type=kind)
                    error = envelope_exception(caught.exception, elapsed_ms=1)["error"]
                    self.assertFalse(error["details"]["request_sent"])
                client._close_pipe_handle()
                with self.assertRaises(mc.TargetUnavailable):
                    client.send_command("reopened")
                with self.assertRaises(mc.MaxTargetMismatchError):
                    mc.MaxClient().select_max_instance(A, original)
                self.assertEqual(self.sent, [])

    def test_environment_pin(self):
        for env in ({"MCP_MAX_PID": str(A)}, {"MCP_MAX_PIPE": pipe(A)}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                client = mc.MaxClient()
                preselected = client.get_selected_max_instance()
                self.assertEqual(preselected["selection_generation"], 0)
                key = preselected["instance_key"]
                self.assertEqual(mc.MaxClient().select_max_instance(A, key)["selection_generation"], 1)
                self.starts[A] += 1
                self.assertFalse(client.get_selected_max_instance()["available"])
                with self.assertRaises(mc.TargetUnavailable):
                    client.send_command("after")
                self.assertEqual(self.sent, [])

    def test_unverified_pipe_or_process(self):
        self.client.select_max_instance(A)
        for peer, start in ((B, START), (None, START), (A, None)):
            self.peer, self.starts[A] = peer, start
            with self.subTest(peer=peer, start=start):
                for kind in ("maxscript", "health"):
                    with self.assertRaises(mc.MaxTargetMismatchError) as caught:
                        self.client.send_command("unsafe", cmd_type=kind)
                    self.assertFalse(caught.exception.details["request_sent"])
                self.assertEqual(self.sent, [])
        self.starts[A] = START
        self.client.send_command("valid")
        self.assertEqual(self.sent, [(A, "valid")])

    def test_control_during_main_request(self):
        self.client.select_max_instance(A)
        with self.client._pipe_lock:
            self.client.send_command("check", cmd_type="health")
            self.starts[A] += 1
            with self.assertRaises(mc.TargetUnavailable):
                self.client.send_command("cancel", cmd_type="native:render_cancel")
        self.assertEqual(self.sent, [(A, "check")])

    def test_retry_rechecks_peer(self):
        self.client.select_max_instance(A)

        def failed_write(*args):
            self.peer = B
            return False

        self.kernel.WriteFile.side_effect = failed_write
        with patch.object(ctypes, "get_last_error", return_value=mc._ERROR_BROKEN_PIPE, create=True):
            with self.assertRaises(mc.MaxTargetMismatchError):
                self.client.send_command("retry")
        self.assertEqual(self.kernel.WriteFile.call_count, 1)

    def test_lost_reply_never_replays(self):
        self.client.select_max_instance(A)
        self.reply.side_effect = BrokenPipeError()
        with self.assertRaises(mc.RequestOutcomeUnknown):
            self.client.send_command("write")
        self.assertEqual(self.sent, [(A, "write")])

    def test_script_entry_points_and_auto_fallback(self):
        from maxmcp.tools.system import python_api
        from maxmcp import server

        with patch.object(server, "client", self.client), patch.object(python_api, "client", self.client), \
                patch("maxmcp.tools.system.routing.client", self.client), \
                patch("maxmcp.tools.system.execute.client", self.client):
            selected = self.client.select_max_instance(A)
            unavailable = json.dumps({"unavailable": "no in-process entry point"})
            fallback = json.dumps({"success": True, "result": unavailable}).encode()

            def respond(*args, **kwargs):
                return fallback if "MCP_RunPython_Result" in self.sent[-1][1] else self.reply.return_value

            self.reply.side_effect = respond
            for where in ("server", "auto"):
                for code in ("mx.tools.select_max_instance(pid=2202)", "mx.tools.release_max_instance()",
                             "mx.call('select_' + 'max_instance', pid=2202)", "mx.call('release_max_instance')"):
                    with self.subTest(code=code, where=where):
                        reply = python_api.run_python(code, where=where)
                        self.assertEqual(reply["ran_in"], "server")
                        self.assertEqual(reply["status"], "error")
                        self.assertEqual(reply["details"]["calls"], [])
                        self.assertEqual(self.client.get_selected_max_instance(), selected)
                result = python_api.run_python("mx.maxscript('box()')\nresult = mx.maxscript('objects.count')",
                                               where=where)
                self.assertEqual(result["result"], "ok")
                self.assertEqual(self.sent[-2:], [(A, "box()"), (A, "objects.count")])
            self.assertTrue(all(pid == A for pid, _ in self.sent))
            self.reply.side_effect = None
            self.reply.return_value = json.dumps({"success": True, "result": json.dumps({"result": 1})}).encode()
            for where in ("max", "auto"):
                self.assertEqual(python_api.run_python("result = 1", where=where)["result"], 1)
            self.client.release_max_instance()
            self.assertEqual(self.client.select_max_instance(B)["target_pid"], B)

    def test_nested_script_errors_report_dispatch_status(self):
        from maxmcp.tools.system import execute, python_api

        self.client.select_max_instance(A)
        run = make_structured_tool(python_api.run_python, pid_guard=True)
        with patch.object(execute, "client", self.client):
            for peer, code, sent in ((B, "TARGET_MISMATCH", False), (A, "REQUEST_OUTCOME_UNKNOWN", True)):
                with self.subTest(code=code):
                    self.peer = peer
                    self.sent.clear()
                    self.reply.return_value = b"broken"
                    reply = run(code="mx.maxscript('box()')", where="server", expected_pid=A)
                    self.assertFalse(reply["ok"])
                    error = reply["error"]
                    self.assertEqual(error["code"], code)
                    self.assertFalse(error["retryable"])
                    details = error["details"]
                    self.assertIs(details["request_sent"], sent)
                    self.assertEqual(details["tool"], "execute_maxscript")
                    self.assertEqual(details["line"], 1)
                    self.assertEqual(self.sent, [(A, "box()")] if sent else [])
                    if not sent:
                        self.assertEqual(details["reason"], "identity_mismatch")
            self.reply.return_value = b'{"success":true,"result":"ok"}'
            valid = run(code="result = mx.maxscript('objects.count')", where="server", expected_pid=A)
            self.assertEqual(valid["result"]["result"], "ok")

    def test_nested_failure_after_modeling_must_not_invite_replay(self):
        from maxmcp.tools.system import execute, python_api

        self.client.select_max_instance(A)
        run = make_structured_tool(python_api.run_python, pid_guard=True)
        busy = mc.MaxBusyError("busy", {"request_sent": False})
        with patch.object(execute, "client", self.client), patch.object(
            self.client, "_ensure_pipe_handle", side_effect=[42, busy]
        ):
            result = run(code="mx.maxscript('box()')\nmx.maxscript('objects.count')", where="server", expected_pid=A)
        self.assertEqual(self.sent, [(A, "box()")])
        error = result["error"]
        self.assertEqual(error["code"], "MAX_BUSY")
        self.assertFalse(error["retryable"])
        self.assertNotIn("request_sent", error["details"])
        self.assertIs(error["details"]["tool_request_sent"], False)
        self.assertIs(error["details"]["repeat_safe"], False)
        self.assertEqual(error["details"]["line"], 2)
        self.assertEqual(len(error["details"]["calls"]), 2)

    def cosmos_fixture(self):
        from maxmcp.tools.cosmos import _cosmos as cosmos

        original = self.client.select_max_instance(A)
        service = MagicMock()
        importer = {"pid": A, "renderer": "vray", "instance_key": original["instance_key"]}
        self.enterContext(patch.object(cosmos, "_context", return_value=(service, importer)))
        self.enterContext(patch.object(cosmos, "_download", return_value={"id": "asset", "revision": 1, "kind": "model"}))
        self.enterContext(patch.object(cosmos, "_summary", side_effect=lambda *_: {"state": "ready"}))
        selection = self.enterContext(patch.object(cosmos, "_selection", return_value=[]))
        snapshot = {"nodes": [], "materials": [], "maps": []}
        self.enterContext(patch.object(cosmos, "_asset_snapshot", return_value=snapshot))
        observed = {**snapshot, "nodes": [{"handle": "1", "name": "chair"}]}
        wait = self.enterContext(patch.object(cosmos, "_wait_import", return_value=observed))
        return cosmos, service, selection, wait, original

    def test_cosmos_temporary_client_cleanup(self):
        cosmos, service, _, _, original = self.cosmos_fixture()
        for error in (None, TimeoutError()):
            service.import_asset.side_effect = error
            temporary = mc.MaxClient()
            with patch.object(cosmos, "MaxClient", return_value=temporary), mc.expect_pid(A):
                result = cosmos.import_asset(self.client, "asset", 1, "vray")
            self.assertEqual(result["state"], "import_unknown" if error else "imported")
            self.assertIsNone(temporary.get_selected_max_instance()["target_pid"])
            self.assertEqual(self.client.get_selected_max_instance(), original)
        self.client.send_command("continue")
        self.assertEqual(self.sent, [(A, "continue")])
        self.starts[A] += 1
        with self.assertRaises(mc.MaxTargetMismatchError):
            cosmos.import_asset(self.client, "asset", 1, "vray")
        self.assertEqual(service.import_asset.call_count, 2)

    def test_cosmos_restoration_failure_preserves_import_outcome(self):
        cosmos, service, selection, wait, original = self.cosmos_fixture()

        def select(client, handles=None):
            if handles is None:
                return [7]
            if handles:
                client.send_command("restore selection")

        selection.side_effect = select
        for observed in (False, True):
            with self.subTest(observed=observed):
                self.starts[A] = START
                service.reset_mock()

                def after_import(client, *args):
                    self.starts[A] += 1
                    if not observed:
                        client.send_command("verify import")
                    return wait.return_value

                wait.side_effect = after_import
                result = cosmos.import_asset(self.client, "asset", 1, "vray")
                service.import_asset.assert_called_once()
                self.assertEqual(result["state"], "imported" if observed else "import_unknown")
                self.assertIs(result["repeat_safe"], False)
                self.assertIn("replaced", result["selection_restore_error"])
                self.assertEqual(self.sent, [])
                self.assertEqual(self.client.get_selected_max_instance()["instance_key"], original["instance_key"])
                if observed:
                    self.assertEqual(result["nodes"][0]["name"], "chair")
                else:
                    self.assertIn("message", result)

    def test_cosmos_release_failure_preserves_timeout(self):
        cosmos, service, _, _, original = self.cosmos_fixture()
        temporary = mc.MaxClient()
        service.import_asset.side_effect = TimeoutError("import timeout")
        with patch.object(cosmos, "MaxClient", return_value=temporary), patch.object(
            temporary, "release_max_instance", side_effect=RuntimeError("release failed")
        ):
            result = cosmos.import_asset(self.client, "asset", 1, "vray")
        self.assertEqual(result["state"], "import_unknown")
        self.assertEqual(result["message"], "import timeout")
        self.assertEqual(result["temporary_client_release_error"], "release failed")
        self.assertFalse(result["repeat_safe"])
        self.assertFalse(cosmos._import_lock.locked())
        self.assertEqual(self.client.get_selected_max_instance(), original)

    def test_python_fallback_requires_explicit_pre_execution_refusal(self):
        from maxmcp.tools.system import python_api

        self.client.select_max_instance(A)
        with patch.object(python_api, "client", self.client), patch.object(
            python_api, "_run_in_server", wraps=python_api._run_in_server
        ) as fallback:
            refusal = {"unavailable": "runner could not load"}
            self.reply.return_value = json.dumps({"success": True, "result": json.dumps(refusal)}).encode()
            failed = python_api.run_python("result = 7", where="max")
            self.assertEqual(failed["status"], "error")
            fallback.assert_not_called()
            result = python_api.run_python("result = 7", where="auto")
            self.assertEqual((result["ran_in"], result["result"]), ("server", 7))
            fallback.assert_called_once()
            executed = {"status": "error", "error": "failed during modeling", "ran_in": "max"}
            self.reply.return_value = json.dumps({"success": True, "result": json.dumps(executed)}).encode()
            self.assertEqual(python_api.run_python("result = 7", where="auto"), executed)
            fallback.assert_called_once()

    def test_ambiguous_replies_never_rerun_python(self):
        from maxmcp.tools.system import python_api

        self.client.select_max_instance(A)
        with patch.object(python_api, "client", self.client), patch.object(python_api, "_run_in_server") as fallback:
            for reply in (b"", b"broken", b'{"success":true,"requestId":"other"}',
                          b'{"success":true,"result":"not JSON"}'):
                with self.subTest(reply=reply):
                    self.reply.return_value = reply
                    with self.assertRaises(mc.RequestOutcomeUnknown):
                        python_api.run_python("mx.maxscript('box()')")
                    fallback.assert_not_called()
            self.reply.return_value = b'{"success":false,"error":"launcher failed"}'
            with self.assertRaises(mc.MaxBridgeError):
                python_api.run_python("mx.maxscript('box()')")
            fallback.assert_not_called()

    def test_custom_pipe_pin_and_tcp_refusal(self):
        with patch.dict(os.environ, MCP_MAX_PIPE=r"\\.\pipe\custom-max"):
            client = mc.MaxClient()
            self.assertEqual(client.get_selected_max_instance()["target_pid"], A)
            self.peer = B
            with self.assertRaises(mc.MaxTargetMismatchError):
                client.send_command("wrong pipe")
        tcp = mc.MaxClient(transport="tcp")
        tcp.select_max_instance(A)
        with self.assertRaises(mc.MaxTargetMismatchError):
            tcp.send_command("unverifiable")
        self.assertEqual(self.sent, [])

    def test_busy_or_access_denied_does_not_move_selection(self):
        original = self.client.select_max_instance(A)
        with patch.object(self.kernel, "CreateFileW", return_value=mc._INVALID_HANDLE):
            for err, failure in ((mc._ERROR_PIPE_BUSY, mc.MaxBusyError),
                                 (mc._ERROR_ACCESS_DENIED, mc.MaxTargetMismatchError)):
                with patch.object(ctypes, "get_last_error", return_value=err, create=True):
                    with self.assertRaises(failure) as caught:
                        self.client.send_command("no dispatch", timeout=0.001)
                    self.assertFalse(caught.exception.details["request_sent"])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.client.get_selected_max_instance(), original)

    def test_tool_context_restored_after_timeout_or_cancellation(self):
        import asyncio

        self.client.select_max_instance(A)
        for failure in (TimeoutError(), asyncio.CancelledError()):
            def interrupted():
                raise failure

            wrapped = make_structured_tool(interrupted, pid_guard=True)
            if isinstance(failure, TimeoutError):
                self.assertFalse(wrapped(expected_pid=B)["ok"])
            else:
                with self.assertRaises(asyncio.CancelledError):
                    wrapped(expected_pid=B)
            self.client.send_command("continue")
        self.assertEqual(self.sent, [(A, "continue"), (A, "continue")])

    def test_generated_launcher_imports_before_running_user_code(self):
        import sys
        from maxmcp.inmax import runner
        from maxmcp.tools.system import python_api

        code = 'name = "桌子"\nresult = mx.maxscript("box()")'
        script = python_api._launcher(code, 25)
        # Execute the exact Python strings embedded in MAXScript, without reloading our test process.
        setup, launch = [json.JSONDecoder().raw_decode(line.strip().removeprefix("py.exec "))[0]
                         for line in script.splitlines() if line.strip().startswith("py.exec ")]
        pymxs = MagicMock()
        self.enterContext(patch.dict(sys.modules, {"pymxs": pymxs}))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch.object(sys, "_maxmcp_stamp", 0, create=True))
        self.enterContext(patch.object(os, "walk", return_value=[]))
        with patch.object(runner, "launch") as run:
            with patch.dict(sys.modules, {"maxmcp.inmax.runner": None}):
                with self.assertRaises(ImportError):
                    exec(setup, {})
            self.assertNotEqual(pymxs.runtime.MCP_RunPython_Result, python_api._PYTHON_READY)
            namespace = {}
            exec(setup, namespace)
            self.assertEqual(pymxs.runtime.MCP_RunPython_Result, python_api._PYTHON_READY)
            run.assert_not_called()
            exec(launch, namespace)
            run.assert_called_once_with(code, 25, namespace["_site"])

    def test_in_max_edit_and_rejected_tool_keep_undo_semantics(self):
        import sys
        from maxmcp.inmax import host, runner, sdk

        pymxs = MagicMock()
        pymxs.runtime.theHold.Holding.return_value = False
        self.enterContext(patch.dict(sys.modules, {"pymxs": pymxs}))
        self.enterContext(patch.object(host, "activate"))
        self.enterContext(patch.object(sdk, "load", return_value=None))
        hold = self.enterContext(patch.object(runner, "_script_hold", return_value={}))

        failure = runner.run_script("rt.box()\nmx.call('release_max_instance')")
        self.assertEqual(failure["code"], "BAD_PARAM")
        self.assertTrue(failure["details"]["request_sent"])
        self.assertFalse(failure["details"]["tool_request_sent"])
        self.assertTrue(failure["details"]["rolled_back"])
        self.assertFalse(failure["retryable"])
        hold.assert_called_with(action="end", commit=False)

        success = runner.run_script("rt.box()\nresult = 2")
        self.assertEqual(success["result"], 2)
        self.assertEqual(pymxs.runtime.box.call_count, 2)
        hold.assert_called_with(action="end", commit=True)
