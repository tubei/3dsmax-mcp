"""Check the local MCP endpoint with the official SDK, independently of the website."""
import argparse
import asyncio
import getpass
import hashlib
import hmac
import math
import secrets
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


BASE = "http://127.0.0.1:8766"
TOOLS = {"list_max_instances", "bind_scene", "query_scene", "capture_viewport",
         "apply_scene_edits", "get_operation_status"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def call(session, name, **args):
    reply = await session.call_tool(name, args)
    if reply.isError:
        raise RuntimeError(f"{name} failed: {reply.content}")
    return reply.structuredContent


def table_parts(length):
    parts = {"Top": ([length, 600, 30], [0, 0, 720])}
    for x in (-1, 1):
        for y in (-1, 1):
            parts[f"Leg{x}_{y}"] = ([50, 50, 720], [x * (length / 2 - 35), y * 265, 0])
    return parts


def verify_parts(scene, handles, length):
    parts = table_parts(length)
    nodes = {n["handle"]: n for n in scene["nodes"]}
    require(scene["node_count"] == len(nodes) == 5, "Expected exactly five independently editable parts")
    for name, handle in handles.items():
        node = nodes[handle]
        size, position = parts[name]
        for field, expected in (("box_size_mm", size), ("size_mm", size), ("position_mm", position)):
            actual = node[field]
            require(len(actual) == 3 and all(math.isclose(x, y, abs_tol=0.1) for x, y in zip(actual, expected)),
                    f"{name} {field} was {actual}; expected {expected}")


async def check_table(session, binding, before, check_undo):
    require(before["node_count"] == 0, "Table test needs an empty scratch scene")
    parts = table_parts(1200)
    edits = [dict(op="create_box", name=name, size_mm=size, position_mm=pos)
             for name, (size, pos) in parts.items()]
    operation = uuid4().hex
    args = dict(binding=binding, operation_id=operation, edits=edits)
    created = await call(session, "apply_scene_edits", **args)
    require(created["state"] == "succeeded", str(created))
    require(await call(session, "apply_scene_edits", **args) == created, "Duplicate dispatch result changed")
    scene = await call(session, "query_scene", binding=binding)
    handles = {n["name"]: n["handle"] for n in scene["nodes"]}
    require(set(handles) == set(parts), "Expected the named tabletop and four legs")
    verify_parts(scene, handles, 1200)

    edits = [dict(op="update_box", handle=handles[name], size_mm=size, position_mm=pos)
             for name, (size, pos) in table_parts(1600).items()]
    operation = uuid4().hex
    resized = await call(session, "apply_scene_edits", binding=binding, operation_id=operation, edits=edits)
    require(resized["state"] == "succeeded", str(resized))
    require(await call(session, "get_operation_status", binding=binding, operation_id=operation) == resized,
            "Status and original result differ")
    verify_parts(await call(session, "query_scene", binding=binding), handles, 1600)
    print("Table passed: five editable parts, exact dimensions, leg movement, duplicate suppression and result readback.")
    if check_undo:
        input("Use Undo once in 3ds Max, then press Enter here: ")
        verify_parts(await call(session, "query_scene", binding=binding), handles, 1200)
        print("One-step undo verified.")


async def smoke(args, code):
    async with httpx.AsyncClient(headers={"Origin": args.origin}, timeout=150, trust_env=False) as client:
        response = await client.post(BASE + "/pair", json={"code": code})
        response.raise_for_status()
        pair = response.json()
        nonce = secrets.token_hex(32)
        check = await client.get(BASE + "/health", params={"device_id": pair["device_id"], "nonce": nonce})
        check.raise_for_status()
        key = hashlib.sha256(("3dsmax-mcp:health-key:v1:" + pair["token"]).encode("ascii")).digest()
        expected = hmac.digest(key, bytes.fromhex(nonce), "sha256").hex()
        require(hmac.compare_digest(check.json()["proof"], expected), "Local service identity check failed")
        client.headers["Authorization"] = "Bearer " + pair["token"]
        async with streamable_http_client(BASE + "/mcp", http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                require({t.name for t in tools} == TOOLS, "Unexpected public tool set")
                print("Paired; service proof, MCP handshake and tool list passed.")
                if args.handshake_only:
                    return
                windows = (await call(session, "list_max_instances"))["instances"]
                pid = args.pid
                if pid is None and len(windows) == 1:
                    pid = windows[0]["pid"]
                require(pid in [w["pid"] for w in windows], f"Select an active Max with --pid. Found {windows}")
                bound = await call(session, "bind_scene", pid=pid)
                binding = bound["binding"]
                scene = await call(session, "query_scene", binding=binding)
                photo = await session.call_tool("capture_viewport", {"binding": binding})
                require(not photo.isError and any(c.type == "image" and c.mimeType == "image/png" and c.data
                                                   for c in photo.content), "Expected viewport PNG bytes")
                print(f"Scene {bound['scene_name']!r}, PID {pid}, {scene['node_count']} nodes; viewport PNG received.")
                if args.table:
                    await check_table(session, binding, scene, args.check_undo)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="Exact HTTPS origin in the local allowlist")
    parser.add_argument("--pid", type=int, help="Required if multiple Max instances are open")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--handshake-only", action="store_true", help="Stop before contacting 3ds Max")
    mode.add_argument("--table", action="store_true", help="Create and resize a table in an empty scratch scene")
    parser.add_argument("--check-undo", action="store_true", help="Prompt for Undo in Max and verify the result")
    args = parser.parse_args()
    if args.check_undo and not args.table:
        parser.error("--check-undo requires --table")
    asyncio.run(smoke(args, getpass.getpass("One-time pairing code from Max: ").strip()))
