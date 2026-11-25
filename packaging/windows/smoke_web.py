"""Check the local MCP endpoint with the official SDK, independently of the website."""
import argparse
import asyncio
import getpass
import hashlib
import hmac
import math
import os
import secrets
import sys
import sysconfig
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client


BASE = "http://127.0.0.1:8766"
SCENE_TOOLS = {"list_max_instances", "bind_scene", "query_scene", "capture_viewport",
               "apply_scene_edits", "get_operation_status"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def call(session, name, **args):
    reply = await session.call_tool(name, args)
    if reply.isError:
        raise RuntimeError(f"{name} failed: {reply.content}")
    return reply.structuredContent


async def catalog(list_items, field, key):
    items = {}
    cursor = None
    seen_cursors = set()
    while True:
        params = types.PaginatedRequestParams(cursor=cursor) if cursor is not None else None
        page = await list_items(params=params)
        for item in getattr(page, field):
            item_key = str(getattr(item, key))
            require(item_key not in items, f"Duplicate {field} entry {item_key!r}")
            items[item_key] = item.model_dump(mode="json", by_alias=True, exclude_none=True)
        cursor = page.nextCursor
        if cursor is None:
            return items
        require(cursor not in seen_cursors, f"Repeated {field} pagination cursor")
        seen_cursors.add(cursor)


async def desktop_snapshot(session):
    initialized = await session.initialize()
    tools = await catalog(session.list_tools, "tools", "name")
    prompts = await catalog(session.list_prompts, "prompts", "name")
    resources = await catalog(session.list_resources, "resources", "uri")
    templates = await catalog(session.list_resource_templates, "resourceTemplates", "uriTemplate")
    response = await call(session, "list_max_instances")
    require(response and response.get("ok") is True, "Expected a successful desktop tool response")
    # Default/selected windows, z-order, titles and process timings can change between clients.
    instances = sorted(
        (entry["pid"], entry["instance_id"], entry["pipe"], entry.get("max_version"))
        for entry in response["result"]["instances"]
    )
    return {
        "initialize": initialized.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"meta"}),
        "tools": tools,
        "prompts": prompts,
        "resources": resources,
        "resource templates": templates,
        "list_max_instances": instances,
    }


def compare_desktop(http, stdio):
    for section in stdio:
        if section in ("tools", "prompts", "resources", "resource templates"):
            expected = stdio[section]
            observed = http[section]
            missing = sorted(expected.keys() - observed.keys())
            extra = sorted(observed.keys() - expected.keys())
            require(not missing and not extra, f"{section} mismatch: HTTP missing {missing}, HTTP extra {extra}")
            for key in sorted(expected):
                require(observed[key] == expected[key], f"{section} metadata or schema differs for {key!r}")
        else:
            require(http[section] == stdio[section], f"{section} differs between HTTP and stdio")


async def read_stdio(args):
    python = args.stdio_python or sys.executable
    checkout = Path(__file__).resolve().parents[2]
    packaged = (Path(sysconfig.get_path("purelib")) / "maxmcp" / "server.py").is_file()
    stdio_args = ["-I", "-m", "maxmcp.server"]
    cwd = None
    if not args.stdio_python and not packaged and (checkout / "maxmcp" / "server.py").is_file():
        stdio_args = ["-E", "-s", "-m", "maxmcp.server"]
        cwd = checkout
    inherited = ("MCP_TOOL_PROFILE", "THREEDSMAX_MCP_TOOL_PROFILE", "MCP_TOOL_DOCS", "THREEDSMAX_MCP_TOOL_DOCS")
    env = {key: os.environ[key] for key in inherited if key in os.environ}
    if args.profile:
        env["MCP_TOOL_PROFILE"] = args.profile
    params = StdioServerParameters(command=python, args=stdio_args, cwd=cwd, env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=30)) as session:
            snapshot = await desktop_snapshot(session)
    require("run_python" in snapshot["tools"], "The desktop tool list is missing run_python")
    if args.profile:
        full_tools = "create_object" in snapshot["tools"]
        require(full_tools == (args.profile == "full"), f"Unexpected tools for the {args.profile} profile")
    return snapshot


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


async def smoke(args, code, stdio):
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
                compare_desktop(await desktop_snapshot(session), stdio)
        print("Standard /mcp matches stdio initialization, tools with schemas, prompts, resources and list_max_instances.")
        if args.handshake_only:
            return
        async with streamable_http_client(BASE + "/scene/mcp", http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                require(
                    set(await catalog(session.list_tools, "tools", "name")) == SCENE_TOOLS,
                    "Unexpected tool set at /scene/mcp",
                )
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", help="Exact HTTPS origin in the local allowlist")
    parser.add_argument("--pid", type=int, help="Required if multiple Max instances are open")
    parser.add_argument("--profile", choices=("code", "full"), help="Stdio profile to compare with the running HTTP service")
    parser.add_argument("--stdio-python", help="Use the specified packaged Python executable for the stdio reference")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--handshake-only", action="store_true", help="Run standard /mcp and stdio parity without scene binding")
    mode.add_argument("--stdio-only", action="store_true", help="Validate the desktop reference without the HTTP service")
    mode.add_argument("--table", action="store_true", help="Create and resize a table in an empty scratch scene")
    parser.add_argument("--check-undo", action="store_true", help="Prompt for Undo in Max and verify the result")
    args = parser.parse_args()
    if args.check_undo and not args.table:
        parser.error("--check-undo requires --table")
    if not args.stdio_only and not args.origin:
        parser.error("--origin is required when contacting the HTTP service")
    stdio = asyncio.run(read_stdio(args))
    print(f"Stdio reference read: {len(stdio['tools'])} tools, {len(stdio['prompts'])} prompts, "
          f"{len(stdio['resources'])} resources.")
    if not args.stdio_only:
        asyncio.run(smoke(args, getpass.getpass("One-time pairing code from Max: ").strip(), stdio))


if __name__ == "__main__":
    main()
