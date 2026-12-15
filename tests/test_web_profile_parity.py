"""Compare real stdio tools and resources with an HTTP desktop worker.

Both transports run the production server with a simulated local Max pipe.
"""

import json
from pathlib import Path
import sys
import unittest

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import LATEST_PROTOCOL_VERSION
from pydantic import AnyUrl
from starlette.testclient import TestClient

from maxmcp.web.config import DEFAULT_PORT, HOST


PROJECT = Path(__file__).resolve().parents[1]
SKILL_URI = "resource://3dsmax-mcp/skill"
ORIGIN = "https://parity.example"
FAKE_MAX = r"""
import ctypes, json, runpy
from unittest.mock import MagicMock
if not hasattr(ctypes, "WinDLL"):
    ctypes.WinDLL = MagicMock()
from maxmcp.core import max_client as mc
mc.process_start_time = lambda pid: 134567890123456789 if pid in (1101, 2202) else None
mc.MaxClient._live_instances = lambda self: [dict(pid=1101, pipe=r"\\.\pipe\3dsmax-mcp-pid-1101", updated=1)]
mc.MaxClient._active_instance = lambda self: None
mc.main_windows = lambda pids: {}
mc._kernel32 = MagicMock()
mc._kernel32.CreateFileW.side_effect = lambda pipe, *args: int(pipe.rsplit("-", 1)[1])
mc.MaxClient._pipe_server_pid = staticmethod(lambda handle: handle)
def write(handle, data, size, written, overlapped):
    written._obj.value = size
    return True
mc._kernel32.WriteFile.side_effect = write
reply = json.dumps({"success": True, "result": json.dumps({"ran_in": "max", "result": 3})}).encode()
mc.MaxClient._await_response = lambda *args, **kwargs: reply
runpy.run_module("maxmcp.server", run_name="__main__", alter_sys=True)
"""


def worker_parameters(profile, docs):
    arguments = ["-c", FAKE_MAX]
    return StdioServerParameters(
        command=sys.executable,
        args=arguments,
        cwd=PROJECT,
        env={
            "MCP_TOOL_PROFILE": profile,
            "MCP_TOOL_DOCS": docs,
            "MCP_MAX_PID": "",
            "MCP_MAX_PIPE": "",
            "MCP_TRIPBACK_MODE": "minimal",
            "MAXMCP_PARENT_WATCHDOG": "0",
        },
    )


class DesktopRpcClient:
    def __init__(self, http):
        self.http = http
        self.sequence = 0

    def initialize(self):
        result, response = self.request("initialize", {
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "clientInfo": {"name": "profile-parity", "version": "1"},
            "capabilities": {},
        })
        self.http.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
        self.http.headers["MCP-Protocol-Version"] = result["protocolVersion"]
        self.request("notifications/initialized", notification=True)
        return result

    def request(self, method, params=None, *, notification=False):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notification:
            self.sequence += 1
            message["id"] = self.sequence
        response = self.http.post("/mcp", json=message)
        response.raise_for_status()
        if notification:
            if response.status_code != 202:
                raise AssertionError(f"{method}: expected HTTP 202, got {response.status_code}")
            return None, response

        if response.headers["content-type"].startswith("text/event-stream"):
            messages = (
                json.loads(line[5:].lstrip()) for line in response.text.splitlines()
                if line.startswith("data:") and line[5:].strip()
            )
            reply = next(item for item in messages if item.get("id") == self.sequence)
        else:
            reply = response.json()
        if reply.get("id") != self.sequence or "result" not in reply:
            raise AssertionError(f"{method}: invalid JSON-RPC response {reply!r}")
        return reply["result"], response


async def stdio_baseline(parameters):
    with anyio.fail_after(30):
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                selection = await session.call_tool("get_selected_max_instance", {})
                results = [
                    ("tools/list", None, await session.list_tools()),
                    ("prompts/list", None, await session.list_prompts()),
                    ("prompts/get", {"name": "max_assistant"}, await session.get_prompt("max_assistant")),
                    ("resources/list", None, await session.list_resources()),
                    ("resources/templates/list", None, await session.list_resource_templates()),
                    ("resources/read", {"uri": SKILL_URI}, await session.read_resource(AnyUrl(SKILL_URI))),
                    ("tools/call", {"name": "get_selected_max_instance", "arguments": {}}, selection),
                ]

                async def call(name, /, **args):
                    reply = await session.call_tool(name, args)
                    results.append(("tools/call", {"name": name, "arguments": args}, reply))
                    return reply.structuredContent

                listing = await call("list_max_instances")
                key = listing["result"]["instances"][0]["instance_key"]
                for extra in ({}, {"expected_instance_key": key}):
                    await call("select_max_instance", pid=1101, **extra)
                    await call("get_selected_max_instance")
                    await call("run_python", code="result = 1 + 2", where="max", expected_pid=1101)
                await call("select_max_instance", pid=1101, expected_instance_key="stale")
                await call("get_selected_max_instance")
                await call("run_python", code="result = 1", where="max", expected_pid=2202)
                await call("describe_class", class_name="Helix", kind="shape", expected_pid=2202)
                await call("query_scene", action="overview", expected_pid=2202)
                await call("query_scene", action="units", expected_pid=2202)
                await call("inspect_object", name="Box001", expected_pid=2202)
    return initialized, results


class BrowserDesktopProfileParityTests(unittest.TestCase):
    def test_code_profile(self):
        self.compare_profile("code")

    def test_full_profile(self):
        for docs in ("hybrid", "signature", "complete"):
            with self.subTest(docs=docs):
                self.compare_profile("full", docs)

    def compare_profile(self, profile, docs="hybrid"):
        from maxmcp.web.desktop import DesktopSessions
        from maxmcp.web.http import create_app

        parameters = worker_parameters(profile, docs)
        direct, results = anyio.run(stdio_baseline, parameters)
        self.assertEqual(direct.serverInfo.version, "2.2.0")
        tools = {tool.name: tool for tool in results[0][2].tools}
        names = set(tools)
        schemas = {name: tool.inputSchema for name, tool in tools.items()}
        select = schemas["select_max_instance"]
        self.assertEqual(select["required"], ["pid"])
        self.assertLessEqual(select.get("minProperties", 0), 1)
        self.assertEqual(select["properties"]["pid"]["type"], "integer")
        self.assertIn("expected_instance_key", select["properties"])
        for query in ("list_max_instances", "get_selected_max_instance"):
            self.assertFalse(schemas[query].get("required"))
            self.assertEqual(schemas[query].get("minProperties", 0), 0)
        for name, schema in schemas.items():
            if name not in {"tool_help", "mx_help", "list_max_instances", "get_selected_max_instance",
                            "select_max_instance", "release_max_instance"}:
                self.assertIn("expected_pid", schema["properties"], name)
        calls = [reply for method, _, reply in results if method == "tools/call"]
        selection = calls[0]
        self.assertFalse(selection.isError)
        self.assertIsNone(selection.structuredContent["result"]["target_pid"])
        _, listing, old, old_check, old_scene, new, new_check, new_scene, stale, after, *wrong_target = (
            reply.structuredContent for reply in calls
        )
        key = listing["result"]["instances"][0]["instance_key"]
        self.assertTrue(key)
        for selected, current, scene in ((old, old_check, old_scene), (new, new_check, new_scene)):
            self.assertEqual(selected["result"], current["result"])
            self.assertEqual(current["result"]["target_pid"], 1101)
            self.assertEqual(current["result"]["instance_key"], key)
            self.assertEqual(scene["result"]["result"], 3)
        self.assertEqual(stale["error"]["code"], "TARGET_MISMATCH")
        self.assertEqual(after, new_check)
        self.assertEqual(len(wrong_target), 5)
        for reply in wrong_target:
            self.assertEqual(reply["error"]["code"], "TARGET_MISMATCH")
            self.assertIs(reply["error"]["details"]["request_sent"], False)
        self.assertIn("run_python", names)
        if profile == "code":
            self.assertEqual(names, {"list_max_instances", "select_max_instance", "get_selected_max_instance",
                                     "release_max_instance", "run_python", "mx_help", "describe_class",
                                     "query_scene", "inspect_object"})
            self.assertNotIn("expected_pid", schemas["mx_help"]["properties"])
            kind = schemas["describe_class"]["properties"]["kind"]
            kinds = {item for variant in kind.get("anyOf", [kind]) for item in variant.get("enum", [])}
            self.assertIn("shape", kinds)
            for name in ("mx_help", "describe_class", "query_scene", "inspect_object"):
                self.assertTrue(tools[name].annotations.readOnlyHint, name)
                self.assertTrue(tools[name].annotations.idempotentHint, name)
        else:
            self.assertEqual("tool_help" in names, docs != "complete")
            self.assertIn("capture_viewport", names)

        port = DEFAULT_PORT if profile == "code" else 19876
        app = create_app((ORIGIN,), port=port, desktop_sessions=DesktopSessions(parameters))
        with TestClient(app, base_url=f"http://{HOST}:{port}",
                        headers={"Origin": ORIGIN, "Accept": "application/json, text/event-stream"}) as http:
            browser = DesktopRpcClient(http)
            self.assert_result_equal(direct, browser.initialize())
            for method, params, expected in results:
                with self.subTest(profile=profile, method=method):
                    actual, _ = browser.request(method, params)
                    self.assert_result_equal(expected, actual)

            if profile == "code":
                # Start B without closing A, then abandon B and use A again.
                session_a = http.headers.pop("Mcp-Session-Id")
                candidate = DesktopRpcClient(http)
                candidate.initialize()
                chosen, _ = candidate.request("tools/call", {"name": "select_max_instance", "arguments": {"pid": 2202}})
                self.assertEqual(chosen["structuredContent"]["result"]["target_pid"], 2202)
                self.assertEqual(http.delete("/mcp").status_code, 200)
                http.headers["Mcp-Session-Id"] = session_a
                current, _ = browser.request("tools/call", {"name": "get_selected_max_instance", "arguments": {}})
                self.assertEqual(current["structuredContent"], new_check)
                scene, _ = browser.request("tools/call", {"name": "run_python", "arguments": {
                    "code": "result = 1 + 2", "where": "max", "expected_pid": 1101}})
                self.assertEqual(scene["structuredContent"], new_scene)

    def assert_result_equal(self, direct, mediated):
        actual = type(direct).model_validate(mediated)
        self.assertEqual(actual.model_dump(mode="json", by_alias=True),
                         direct.model_dump(mode="json", by_alias=True))


if __name__ == "__main__":
    unittest.main()
