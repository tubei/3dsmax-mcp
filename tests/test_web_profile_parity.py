"""Compare real stdio tools and resources with an HTTP desktop worker.

The tests don't need a running Max instance. On non-Windows hosts, only the
Windows DLL loader is replaced inside the stdio subprocess. No bridged Max
command is sent, and the production entry point still registers every tool.
"""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import LATEST_PROTOCOL_VERSION
from pydantic import AnyUrl
from starlette.testclient import TestClient

from maxmcp.web.auth import PairingStore
from maxmcp.web.config import DEFAULT_PORT, HOST


PROJECT = Path(__file__).resolve().parents[1]
SKILL_URI = "resource://3dsmax-mcp/skill"
ORIGIN = "https://parity.example"
NO_WINDOWS_DLL = (
    "import ctypes,runpy,sys;"
    "from unittest.mock import MagicMock;"
    "ctypes.WinDLL=MagicMock();"
    "sys.path.insert(0,sys.argv.pop(1));"
    "runpy.run_module('maxmcp.server',run_name='__main__',alter_sys=True)"
)


def worker_parameters(profile):
    arguments = ["-m", "maxmcp.server"] if os.name == "nt" else ["-c", NO_WINDOWS_DLL, str(PROJECT)]
    return StdioServerParameters(
        command=sys.executable,
        args=arguments,
        cwd=PROJECT,
        env={
            "MCP_TOOL_PROFILE": profile,
            "MCP_TOOL_DOCS": "hybrid",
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
    return initialized, results


class BrowserDesktopProfileParityTests(unittest.TestCase):
    def test_code_profile(self):
        self.compare_profile("code")

    def test_full_profile(self):
        self.compare_profile("full")

    def compare_profile(self, profile):
        from maxmcp.web.desktop import DesktopSessions
        from maxmcp.web.http import create_app

        parameters = worker_parameters(profile)
        direct, results = anyio.run(stdio_baseline, parameters)
        names = {tool.name for tool in results[0][2].tools}
        selection = results[-1][2]
        self.assertFalse(selection.isError)
        self.assertIsNone(selection.structuredContent["result"]["target_pid"])
        self.assertIn("run_python", names)
        if profile == "code":
            self.assertEqual(names, {"list_max_instances", "select_max_instance", "get_selected_max_instance",
                                     "release_max_instance", "run_python"})
        else:
            self.assertIn("tool_help", names)
            self.assertIn("capture_viewport", names)

        with TemporaryDirectory() as temporary:
            store = PairingStore(Path(temporary) / "auth.sqlite3")
            port = DEFAULT_PORT if profile == "code" else 19876
            app = create_app((ORIGIN,), store, port=port, desktop_sessions=DesktopSessions(parameters))
            with TestClient(app, base_url=f"http://{HOST}:{port}",
                            headers={"Origin": ORIGIN, "Accept": "application/json, text/event-stream"}) as http:
                paired = http.post("/pair", json={"code": store.issue_code()})
                paired.raise_for_status()
                http.headers["Authorization"] = "Bearer " + paired.json()["token"]
                browser = DesktopRpcClient(http)
                self.assert_result_equal(direct, browser.initialize())
                for method, params, expected in results:
                    with self.subTest(profile=profile, method=method):
                        actual, _ = browser.request(method, params)
                        self.assert_result_equal(expected, actual)

    def assert_result_equal(self, direct, mediated):
        actual = type(direct).model_validate(mediated)
        self.assertEqual(actual.model_dump(mode="json", by_alias=True),
                         direct.model_dump(mode="json", by_alias=True))


if __name__ == "__main__":
    unittest.main()
