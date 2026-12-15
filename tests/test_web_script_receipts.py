"""Exercise script failure receipts through the registered MCP tools with a fake Max bridge."""

import ctypes
import json
import sys
import unittest
from unittest.mock import MagicMock, PropertyMock, call, patch

import anyio

with patch.object(ctypes, "WinDLL", getattr(ctypes, "WinDLL", MagicMock()), create=True):
    from maxmcp.core.max_client import (
        AmbiguousMaxInstanceError,
        DialogBlocked,
        MaxBridgeError,
        MaxBusyError,
        MaxNotRespondingError,
        RequestOutcomeUnknown,
    )
    from maxmcp.core.tool_response import envelope_exception
    from maxmcp.server import client, mcp

from maxmcp.inmax import binding, host, runner, sdk
from maxmcp.mx import _script


class ScriptReceiptTests(unittest.TestCase):
    def setUp(self):
        self.send = self.enterContext(patch.object(client, "send_command", side_effect=self.fake_server_bridge))
        self.native = self.enterContext(patch.object(type(client), "native_available", new_callable=PropertyMock,
                                                    return_value=True))

    def fake_server_bridge(self, command, *, cmd_type="maxscript", **_):
        if cmd_type == "maxscript":
            return {"result": json.dumps({"unavailable": "runner could not load"})}
        if cmd_type == "native:scene_snapshot":
            return {"result": '{"node_count": 1}'}
        if cmd_type == "native:parameters":
            return {"result": json.dumps({"action": json.loads(command)["action"]})}
        self.fail(f"Unexpected bridge command {cmd_type}")

    def call_tool(self, name, **arguments):
        return anyio.run(mcp._tool_manager.call_tool, name, arguments)

    def assert_receipt(self, reply, code, *, dispatched, side_effects):
        self.assertIs(reply["ok"], False)
        error = reply["error"]
        self.assertEqual(error["code"], code)
        details = error["details"]
        self.assertIs(details["dispatched"], dispatched)
        self.assertEqual(details["side_effects"], side_effects)
        return details

    def test_pre_execution_rejections(self):
        for code, where in (("  \n", "auto"), ("if : pass", "server"), ("result = 1", "neither")):
            with self.subTest(code=code, where=where):
                reply = self.call_tool("run_python", code=code, where=where)
                self.assert_receipt(reply, "BAD_PARAM", dispatched=False, side_effects="none")
        self.send.assert_not_called()

    def test_syntax_errors_are_rejected_before_launch(self):
        for where in ("auto", "max", "server"):
            with self.subTest(where=where):
                reply = self.call_tool("run_python", code="x = 1\nif : pass", where=where)
                details = self.assert_receipt(reply, "BAD_PARAM", dispatched=False, side_effects="none")
                self.assertEqual((details["line"], details["source"]), (2, "if : pass"))
        self.send.assert_not_called()

    def test_invalid_pid_cannot_be_coerced_to_a_target(self):
        for pid in (0, -1, True, False):
            with self.subTest(pid=pid):
                reply = self.call_tool("run_python", code="pass", expected_pid=pid)
                self.assert_receipt(reply, "BAD_PARAM", dispatched=False, side_effects="none")
        self.send.assert_not_called()

    def test_ambiguous_instance_was_not_sent(self):
        self.send.side_effect = AmbiguousMaxInstanceError("Choose a target")
        reply = self.call_tool("run_python", code="pass")
        details = self.assert_receipt(reply, "AMBIGUOUS", dispatched=False, side_effects="none")
        self.assertIs(details["request_sent"], False)

    def test_launcher_errors_have_conservative_receipts(self):
        for exc in (DialogBlocked("id", "maxscript", []), MaxBridgeError("bridge failed", {}),
                    ConnectionError("connection lost"), BrokenPipeError("broken pipe"),
                    MaxBusyError("busy", {"request_sent": 0}), MaxBusyError("busy", {"executed": False}),
                    MaxBridgeError(
                        json.dumps({"message": "failed", "details": "raw context"}), {})):
            with self.subTest(exc=exc):
                self.send.side_effect = exc
                reply = self.call_tool("run_python", code="pass")
                details = reply["error"]["details"]
                self.assertIs(details["dispatched"], True)
                self.assertEqual(details["side_effects"], "unknown")
                if isinstance(exc, DialogBlocked):
                    self.assertIs(details["request_sent"], True)
                    self.assertEqual(details["request_id"], "id")
                ordinary = envelope_exception(exc, elapsed_ms=0, tool_name="query_scene")
                self.assertNotIn("dispatched", ordinary["error"].get("details", {}))
                self.assertNotIn("side_effects", ordinary["error"].get("details", {}))

    def test_incomplete_launcher_error_has_unknown_effects(self):
        self.send.side_effect = None
        self.send.return_value = {"result": json.dumps({"status": "error", "code": "SCRIPT_ERROR",
                                                        "error": "runner failed", "details": {"line": 2}})}
        reply = self.call_tool("run_python", code="pass")
        details = self.assert_receipt(reply, "SCRIPT_ERROR", dispatched=True, side_effects="unknown")
        self.assertEqual(details["line"], 2)

    def test_server_runtime_exceptions_use_script_error(self):
        scripts = (
            "assert False, 'test assertion'",
            "raise RuntimeError('unknown class or named pipe timed out')",
            "raise ValueError('invalid parameter')",
            "import disallowed_module",
        )
        for code in scripts:
            with self.subTest(code=code):
                reply = self.call_tool("run_python", code=code, where="server")
                self.assert_receipt(reply, "SCRIPT_ERROR", dispatched=True, side_effects="none")
        self.send.assert_not_called()

    def test_server_timeout_uses_script_timeout(self):
        reply = self.call_tool("run_python", code="raise TimeoutError()", where="server")
        self.assert_receipt(reply, "SCRIPT_TIMEOUT", dispatched=True, side_effects="unknown")

    def test_auto_fallback_traces_read_only_actions(self):
        reply = self.call_tool("run_python", code=(
            "mx.tools.query_scene(action='overview')\n"
            "mx.tools.parameters(class_name='Helix', kind='shape')\n"
            "mx.tools.parameters(action='get', handle=1, names=['radius'])\n"
            "assert False"
        ))
        details = self.assert_receipt(reply, "SCRIPT_ERROR", dispatched=True, side_effects="none")
        self.assertEqual([entry["tool"] for entry in details["calls"]], ["query_scene", "parameters", "parameters"])
        self.assertTrue(all(entry["read_only"] for entry in details["calls"]))
        self.assertEqual([entry.kwargs["cmd_type"] for entry in self.send.mock_calls],
                         ["maxscript", "native:scene_snapshot", "native:parameters", "native:parameters"])

    def test_help_and_lookup_failure_leave_no_possible_tool_dispatch(self):
        for script, code in (("mx.help('no_such_tool')", "NOT_FOUND"), ("mx.find_tools(None)", "SCRIPT_ERROR")):
            with self.subTest(script=script):
                reply = self.call_tool("run_python", code=script, where="server")
                details = self.assert_receipt(reply, code, dispatched=True, side_effects="none")
                self.assertEqual(details["calls"], [])
                self.assertNotIn("repeat_safe", details)
        self.send.assert_not_called()

    def test_failed_read_keeps_its_own_error_code(self):
        self.send.side_effect = MaxBridgeError(json.dumps({"code": "NOT_FOUND", "message": "owner missing"}), {})
        reply = self.call_tool("run_python", code="mx.tools.parameters(action='describe', handle=1)", where="server")
        details = self.assert_receipt(reply, "NOT_FOUND", dispatched=True, side_effects="none")
        self.assertTrue(details["calls"][0]["read_only"])

    def test_local_help_after_a_read_does_not_mark_the_script_unsafe(self):
        reply = self.call_tool("run_python", code=(
            "mx.tools.query_scene(action='overview')\n"
            "mx.tools.mx_help(name='no_such_tool')"
        ), where="server")
        details = self.assert_receipt(reply, "NOT_FOUND", dispatched=True, side_effects="none")
        self.assertNotIn("repeat_safe", details)
        self.assertIs(details["calls"][-1]["dispatched"], False)
        self.send.assert_called_once()

    def test_invalid_script_parameter_kind_is_rejected_before_the_bridge(self):
        reply = self.call_tool("run_python", code="mx.params(class_name='Helix', kind='object')", where="server")
        details = self.assert_receipt(reply, "BAD_PARAM", dispatched=True, side_effects="none")
        self.assertIs(details["calls"][0]["dispatched"], False)
        self.send.assert_not_called()

    def test_failed_write_may_have_dispatched(self):
        self.send.side_effect = MaxBridgeError(json.dumps({"code": "BAD_PARAM", "message": "write failed"}), {})
        reply = self.call_tool("run_python", code=(
            "mx.tools.parameters(action='set', handle=1, values={'radius': 3})"
        ), where="server")
        details = self.assert_receipt(reply, "BAD_PARAM", dispatched=True, side_effects="unknown")
        self.assertTrue(details["calls"][0]["dispatched"])

    def test_server_write_stays_unknown_after_reported_trace_limit(self):
        reply = self.call_tool("run_python", code=(
            f"for i in range({_script.TRACE_LIMIT}): mx.tools.query_scene(action='overview')\n"
            "mx.tools.parameters(action='set', handle=1, values={'radius': 3})\n"
            "assert False"
        ), where="server")
        details = self.assert_receipt(reply, "SCRIPT_ERROR", dispatched=True, side_effects="unknown")
        self.assertEqual(len(details["calls"]), _script.TRACE_LIMIT)
        self.assertEqual(details["calls_total"], _script.TRACE_LIMIT + 1)
        payload = json.loads(self.send.call_args.args[0])
        self.assertEqual(payload["action"], "set")

    def test_read_only_prefix_preserves_retryable_and_request_sent(self):
        self.send.side_effect = [{"result": "{}"}, MaxBusyError("busy", {"request_sent": False})]
        reply = self.call_tool("run_python", where="server", code=(
            "mx.tools.query_scene(action='overview')\n"
            "mx.tools.parameters(action='describe', handle=1)"
        ))
        details = self.assert_receipt(reply, "MAX_BUSY", dispatched=True, side_effects="none")
        self.assertIs(reply["error"]["retryable"], True)
        self.assertIs(details["request_sent"], False)
        self.assertNotIn("tool_request_sent", details)
        self.assertNotIn("repeat_safe", details)

    def test_refused_write_request_does_not_prove_the_tool_was_safe(self):
        def rejected_write(command, *, cmd_type="maxscript", **kwargs):
            if cmd_type == "native:parameters":
                raise MaxBridgeError(json.dumps({
                    "code": "USER_BUSY", "message": "not sent", "details": {"request_sent": False},
                }), {})
            return self.fake_server_bridge(command, cmd_type=cmd_type, **kwargs)

        self.send.side_effect = rejected_write
        reply = self.call_tool("run_python", code=(
            "mx.tools.query_scene(action='overview')\n"
            "mx.tools.parameters(action='set', handle=1, values={'radius': 3})"
        ), where="server")
        details = self.assert_receipt(reply, "USER_BUSY", dispatched=True, side_effects="unknown")
        self.assertTrue(details["calls"][-1]["dispatched"])
        self.assertFalse(reply["error"]["retryable"])

    def test_a_write_before_a_failed_readback_stays_unknown(self):
        self.native.return_value = False
        self.send.side_effect = [
            {"result": '{"cloned": ["Box002"], "handles": [2]}'},
            MaxBusyError("readback not sent", {"request_sent": False}),
        ]
        reply = self.call_tool("run_python", code="mx.tools.clone_objects(names=['Box001'])", where="server")
        details = self.assert_receipt(reply, "MAX_BUSY", dispatched=True, side_effects="unknown")
        self.assertTrue(details["calls"][0]["dispatched"])
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("maxOps.cloneNodes", self.send.call_args_list[0].args[0])

    def test_a_write_during_exception_formatting_stays_unknown(self):
        reply = self.call_tool("run_python", code=(
            "class Failure(RuntimeError):\n"
            "    def __str__(self):\n"
            "        mx.tools.parameters(action='set', handle=1, values={'radius': 3})\n"
            "        return 'error message'\n"
            "raise Failure()"
        ), where="server")
        details = self.assert_receipt(reply, "SCRIPT_ERROR", dispatched=True, side_effects="unknown")
        self.assertEqual([entry["tool"] for entry in details["calls"]], ["parameters"])
        self.send.assert_called_once()

    def fake_in_max(self, script, *, timeout_s=300, holding=False, refuse_begin=False):
        pymxs = MagicMock()
        pymxs.runtime.theHold.Holding.return_value = holding
        self.enterContext(patch.dict(sys.modules, {"pymxs": pymxs}))
        self.enterContext(patch.object(host, "activate"))
        self.enterContext(patch.object(sdk, "load", return_value=None))
        self.enterContext(patch.object(binding, "available", return_value=True))

        hold_actions = MagicMock()

        def bridge_call(request):
            payload = json.loads(request)
            self.assertEqual(payload["type"], "native:script_hold")
            arguments = json.loads(payload["command"])
            hold_actions(**arguments)
            if refuse_begin and arguments["action"] == "begin":
                return b'{"success": false, "error": {"code": "USER_BUSY", "message": "undo already open"}}'
            return b'{"success": true, "result": {}}'

        self.enterContext(patch.object(binding, "bridge_call", side_effect=bridge_call))

        def launch(command, *, cmd_type, **_):
            self.assertEqual(cmd_type, "maxscript")
            runner.launch(script, timeout_s)
            return {"result": pymxs.runtime.MCP_RunPython_Result}

        self.send.side_effect = launch
        return pymxs.runtime, hold_actions

    def test_max_already_holding_refuses_before_opening_step(self):
        code = "rt.box()"
        rt, hold = self.fake_in_max(code, holding=True)
        reply = self.call_tool("run_python", code=code)
        self.assert_receipt(reply, "USER_BUSY", dispatched=False, side_effects="none")
        rt.box.assert_not_called()
        hold.assert_not_called()

    def test_maxscript_launcher_refuses_while_holding(self):
        def holding(command, *, cmd_type, **_):
            self.assertEqual(cmd_type, "maxscript")
            _, literal = command.split("if theHold.Holding() then\n", 1)
            # Return the JSON literal from the generated MAXScript's Holding branch.
            result, _ = json.JSONDecoder().raw_decode(literal.lstrip())
            return {"result": result}

        self.send.side_effect = holding
        reply = self.call_tool("run_python", code="rt.box()")
        self.assert_receipt(reply, "USER_BUSY", dispatched=False, side_effects="none")
        self.send.assert_called_once()

    def test_transport_refusal_before_sending_preserves_non_dispatch(self):
        self.send.side_effect = MaxBusyError("bridge busy", {"request_sent": False})
        reply = self.call_tool("run_python", code="result = 7")
        details = self.assert_receipt(reply, "MAX_BUSY", dispatched=False, side_effects="none")
        self.assertIs(details["request_sent"], False)
        self.send.assert_called_once()

    def test_queue_cancellation_after_sending_did_not_start_the_script(self):
        for exc in (MaxBusyError, MaxNotRespondingError):
            with self.subTest(exc=exc):
                self.send.reset_mock()
                self.send.side_effect = exc("queue timeout", {"request_sent": True, "executed": False})
                reply = self.call_tool("run_python", code="result = 7")
                details = self.assert_receipt(reply, exc.code, dispatched=False, side_effects="none")
                self.assertIs(details["request_sent"], True)
                self.assertIs(details["executed"], False)
                self.send.assert_called_once()

    def test_nested_queue_cancellation_cannot_erase_an_earlier_write(self):
        self.send.side_effect = [
            {"result": "{}"},
            MaxBusyError("queue timeout", {"request_sent": True, "executed": False}),
        ]
        reply = self.call_tool("run_python", where="server", code=(
            "mx.tools.parameters(action='set', handle=1, values={'radius': 3})\n"
            "mx.tools.query_scene(action='units')"
        ))
        self.assert_receipt(reply, "MAX_BUSY", dispatched=True, side_effects="unknown")
        self.assertEqual(self.send.call_count, 2)

    def test_lost_or_unparseable_launcher_reply_stays_unknown(self):
        self.send.return_value = {"result": "not JSON"}
        for failure in (RequestOutcomeUnknown("bridge reply lost"), None):
            with self.subTest(failure=failure):
                self.send.reset_mock()
                self.send.side_effect = failure
                reply = self.call_tool("run_python", code="result = 7")
                details = self.assert_receipt(reply, "REQUEST_OUTCOME_UNKNOWN", dispatched=True, side_effects="unknown")
                self.assertIs(details["request_sent"], True)
                self.send.assert_called_once()

    def test_max_bridge_refuses_to_open_step(self):
        code = "rt.box()"
        rt, hold = self.fake_in_max(code, refuse_begin=True)
        reply = self.call_tool("run_python", code=code)
        self.assert_receipt(reply, "USER_BUSY", dispatched=False, side_effects="none")
        rt.box.assert_not_called()
        hold.assert_called_once_with(action="begin", label=runner.UNDO_LABEL)

    def test_max_syntax_error_never_opens_step(self):
        code = "rt.box()\nif : pass"
        rt, hold = self.fake_in_max(code)
        # Simulate a Max interpreter rejecting syntax accepted by the server.
        reply = self.call_tool("run_python", code="pass", where="max")
        self.assert_receipt(reply, "BAD_PARAM", dispatched=False, side_effects="none")
        self.send.assert_called_once()
        rt.box.assert_not_called()
        hold.assert_not_called()

    def test_max_runtime_exception_stays_unknown_after_rollback(self):
        code = "rt.box()\nraise OSError('test failure')"
        rt, hold = self.fake_in_max(code)
        reply = self.call_tool("run_python", code=code)
        details = self.assert_receipt(reply, "SCRIPT_ERROR", dispatched=True, side_effects="unknown")
        self.assertTrue(details["rolled_back"])
        rt.box.assert_called_once_with()
        self.assertEqual(hold.mock_calls, [call(action="begin", label=runner.UNDO_LABEL),
                                          call(action="end", commit=False)])

    def test_max_syntax_error_raised_during_execution_is_a_script_error(self):
        code = "rt.box()\ncompile('if : pass', '<nested>', 'exec')"
        rt, _ = self.fake_in_max(code)
        reply = self.call_tool("run_python", code=code, where="max")
        self.assert_receipt(reply, "SCRIPT_ERROR", dispatched=True, side_effects="unknown")
        self.assertIn("SyntaxError", reply["error"]["message"])
        rt.box.assert_called_once_with()

    def test_max_timeout_stays_unknown_after_rollback(self):
        code = "import time\nend = time.monotonic() + 3\nwhile time.monotonic() < end: pass"
        _, hold = self.fake_in_max(code, timeout_s=1)
        reply = self.call_tool("run_python", code=code, timeout_s=1)
        self.assert_receipt(reply, "SCRIPT_TIMEOUT", dispatched=True, side_effects="unknown")
        hold.assert_called_with(action="end", commit=False)

    def test_non_script_validation_has_no_script_receipt(self):
        self.send.side_effect = ValueError("parameter must be greater than zero")
        reply = self.call_tool("query_scene", action="overview")
        self.assertIs(reply["ok"], False)
        self.assertEqual(reply["error"]["code"], "BAD_PARAM")
        self.assertNotIn("side_effects", reply["error"].get("details", {}))
        self.assertNotIn("dispatched", reply["error"].get("details", {}))

    def test_unclassified_runtime_failure_is_not_a_parameter_rejection(self):
        for error in (RuntimeError("failed while building the result"), OSError(22, "Invalid argument"),
                      RuntimeError("invalid parameter returned by renderer")):
            with self.subTest(error=error):
                reply = envelope_exception(error, elapsed_ms=0)
                self.assertEqual(reply["error"]["code"], "ERROR")


if __name__ == "__main__":
    unittest.main()
