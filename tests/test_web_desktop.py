import json
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from mcp.client.stdio import StdioServerParameters
from starlette.testclient import TestClient

from maxmcp.web.desktop import DesktopSessions


WORKER = """
import json, os, pathlib, sys, time
marker = pathlib.Path(sys.argv[1])
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        if message.get("method") == "notifications/cancelled":
            request_id = message["params"]["requestId"]
            print(json.dumps({"jsonrpc":"2.0","id":request_id,"error":{"code":0,"message":"cancelled"}}), flush=True)
        continue
    if message.get("method") == "initialize":
        if sys.argv[2] == "crash":
            break
        if sys.argv[2] == "hang":
            sys.stdin.readline()
            break
        result = {"capabilities":{"resources":{}}, "protocolVersion":"2025-11-25","serverInfo":{"name":"test","version":"1"}}
    elif message["method"] == "wait":
        marker.with_suffix(".started").touch()
        continue
    elif message["method"] == "fail":
        break
    else:
        token = message.get("params", {}).get("_meta", {}).get("progressToken")
        if token is not None:
            print(json.dumps({"jsonrpc":"2.0","method":"notifications/progress","params":{
                "progressToken":token,"progress":1,
            }}), flush=True)
        result = {"contents":[{"uri":"test://worker", "text":str(os.getpid())}]}
    print(json.dumps({"jsonrpc":"2.0","id":message["id"],"result":result}), flush=True)
marker.write_text("closed")
"""


class DesktopSessionsTests(unittest.TestCase):
    def client(self, mode="normal", **options):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        marker = Path(directory) / "exit"
        sessions = DesktopSessions(StdioServerParameters(
            command=sys.executable, args=["-I", "-c", WORKER, str(marker), mode],
        ), **options)

        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                await receive()
                async with sessions.run():
                    await send({"type": "lifespan.startup.complete"})
                    await receive()
                await send({"type": "lifespan.shutdown.complete"})
                return
            scope["state"]["device_id"] = dict(scope["headers"])[b"x-test-device"].decode()
            return await sessions.handle(scope, receive, send)

        return self.enterContext(TestClient(app)), marker

    def request(self, client, method, session_id=None, device="one", **extra):
        headers = {"x-test-device": device, "Accept": "application/json, text/event-stream"}
        if session_id is not None:
            headers["Mcp-Session-Id"] = session_id
        if method == "DELETE":
            return client.delete("/mcp", headers=headers)
        return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": method, "method": method, **extra})

    def initialize(self, client, device="one"):
        return self.request(client, "initialize", device=device, params={
            "capabilities": {}, "protocolVersion": "2025-11-25", "clientInfo": {"name": "test", "version": "1"},
        })

    def test_paired_sessions_are_isolated_and_terminate(self):
        client, marker = self.client()
        first = self.initialize(client)
        second = self.initialize(client)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        session_a = first.headers["Mcp-Session-Id"]
        session_b = second.headers["Mcp-Session-Id"]
        self.assertNotEqual(session_a, session_b)
        uri = {"uri": "test://worker"}
        worker_a = self.request(client, "resources/read", session_a, params=uri)
        worker_b = self.request(client, "resources/read", session_b, params=uri)
        self.assertEqual(worker_a.status_code, 200, worker_a.text)
        self.assertEqual(worker_b.status_code, 200, worker_b.text)
        self.assertNotEqual(worker_a.text, worker_b.text)
        self.assertEqual(self.request(client, "resources/read", session_a, device="two", params=uri).status_code, 404)
        self.assertEqual(self.request(client, "DELETE", session_a).status_code, 200)
        self.assertEqual(self.request(client, "resources/read", session_a, params=uri).status_code, 404)
        deadline = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(marker.exists())

    def test_worker_exit_at_initialization(self):
        client, _ = self.client("crash")
        reply = self.initialize(client)
        self.assertEqual(reply.status_code, 502, reply.text)
        self.assertEqual(reply.json()["id"], "initialize")

    def test_startup_timeout(self):
        client, _ = self.client("hang", startup_timeout=0.2)
        started = time.monotonic()
        reply = self.initialize(client)
        self.assertEqual(reply.status_code, 504, reply.text)
        self.assertLess(time.monotonic() - started, 2)

    def test_invalid_initial_accept_does_not_reserve_worker(self):
        client, _ = self.client(max_sessions=1)
        rejected = client.post("/mcp", headers={
            "x-test-device": "one", "Accept": "text/event-stream",
        }, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(rejected.status_code, 406)
        self.assertEqual(self.initialize(client).status_code, 200)

    def test_idle_worker_reaped(self):
        client, marker = self.client(idle_timeout=0.075)
        response = self.initialize(client)
        session_id = response.headers["Mcp-Session-Id"]
        deadline = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(marker.exists())
        self.assertEqual(self.request(client, "resources/read", session_id).status_code, 404)

    def test_progress_and_cancellation_are_relayed(self):
        client, marker = self.client()
        session_id = self.initialize(client).headers["Mcp-Session-Id"]
        reply = self.request(client, "tools/call", session_id, params={"_meta": {"progressToken": "progress"}})
        self.assertIn('"method":"notifications/progress"', reply.text)
        self.assertIn('"id":"tools/call"', reply.text)
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.request, client, "wait", session_id)
            deadline = time.monotonic() + 2
            while not marker.with_suffix(".started").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            notification = client.post("/mcp", headers={
                "Mcp-Session-Id": session_id, "x-test-device": "one",
                "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "wait"},
            })
            self.assertEqual(notification.status_code, 202)
            self.assertIn('"message":"cancelled"', pending.result(timeout=2).text)

    def test_worker_crash_during_call_returns_rpc_error_and_expires_session(self):
        client, _ = self.client()
        session_id = self.initialize(client).headers["Mcp-Session-Id"]
        result = self.request(client, "fail", session_id)
        self.assertIn('"id":"fail"', result.text)
        self.assertIn('"message":"Desktop MCP process disconnected"', result.text)
        self.assertEqual(self.request(client, "resources/list", session_id).status_code, 404)

    def test_revocation_terminates_an_active_session(self):
        owners = {"one"}
        with patch("maxmcp.web.desktop._REVOCATION_POLL_INTERVAL", 0.05):
            client, marker = self.client(paired_devices=lambda: owners.copy())
            session_id = self.initialize(client).headers["Mcp-Session-Id"]
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(self.request, client, "wait", session_id)
                deadline = time.monotonic() + 2
                while not marker.with_suffix(".started").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.with_suffix(".started").exists())
                owners.clear()
                pending.result(timeout=2)
                self.assertEqual(self.request(client, "resources/list", session_id).status_code, 404)
