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


SCENE_PREVIEW = """
if not mx.show(mx.tools.capture_viewport(source="active", max_width=960)):
    raise RuntimeError("No viewport image was captured")
result = {"name": str(rt.maxFileName) or "Untitled", "node_count": len(sdk.nodes)}
"""

TABLE_MEASUREMENTS = """
unit = rt.units.decodeValue("1mm")
result = {}
for node in sdk.nodes:
    box = rt.getAnimByHandle(node.handle)
    low, high = node.bbox
    result[node.name] = {
        "handle": node.handle,
        "parameters_mm": [box.width / unit, box.length / unit, box.height / unit],
        "size_mm": [(high[i] - low[i]) / unit for i in range(3)],
        "bottom_mm": [(low[0] + high[0]) / (2 * unit), (low[1] + high[1]) / (2 * unit), low[2] / unit],
    }
"""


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


def table_parts(prefix, length):
    parts = {"Top": ([length, 600, 30], [0, 0, 720])}
    for x in (-1, 1):
        for y in (-1, 1):
            parts[f"Leg{x}_{y}"] = ([50, 50, 720], [x * (length / 2 - 35), y * 265, 0])
    return {f"{prefix}_{name}": dimensions for name, dimensions in parts.items()}


def verify_parts(nodes, parts):
    require(set(nodes) == set(parts), "Expected exactly the named tabletop and four legs")
    handles = {name: node["handle"] for name, node in nodes.items()}
    require(len(set(handles.values())) == 5, "Expected five independently editable parts")
    for name, (size, position) in parts.items():
        node = nodes[name]
        for field, expected in (("parameters_mm", size), ("size_mm", size), ("bottom_mm", position)):
            actual = node[field]
            require(len(actual) == 3 and all(math.isclose(x, y, abs_tol=0.1) for x, y in zip(actual, expected)),
                    f"{name} {field} was {actual}; expected {expected}")
    return handles


async def run_in_max(session, pid, code, *, image=False):
    reply = await session.call_tool("run_python", {
        "code": code, "where": "max", "expected_pid": pid, "timeout_s": 60,
    })
    payload = reply.structuredContent or {}
    require(not reply.isError and payload.get("ok") is True, f"run_python failed: {payload.get('error') or reply.content}")
    script = payload["result"]
    require(script.get("ran_in") == "max", "Expected run_python to execute inside 3ds Max")
    if image:
        require(any(item.type == "image" and item.mimeType == "image/png" and item.data for item in reply.content),
                "Expected viewport PNG bytes")
    return script.get("result")


async def check_table(session, pid, check_undo):
    prefix = f"MCP_Smoke_{uuid4().hex[:8]}"
    initial = table_parts(prefix, 1200)
    resized = table_parts(prefix, 1600)
    await run_in_max(session, pid, f"parts = {initial!r}\n" + """
if len(sdk.nodes) or str(rt.maxFileName):
    raise RuntimeError("Table test needs an empty, unsaved scratch scene")
unit = rt.units.decodeValue("1mm")
for name, (size, bottom) in parts.items():
    width, length, height = [value * unit for value in size]
    mx.box(name, width, length, height, pos=[value * unit for value in bottom], pos_mode="ground")
""")
    handles = verify_parts(await run_in_max(session, pid, TABLE_MEASUREMENTS), initial)

    await run_in_max(session, pid, f"parts = {resized!r}\nhandles = {handles!r}\n" + """
if {node.name: node.handle for node in sdk.nodes} != handles or str(rt.maxFileName):
    raise RuntimeError("The scratch scene or table parts changed")
unit = rt.units.decodeValue("1mm")
for name, (size, bottom) in parts.items():
    node = sdk.nodes[name]
    if node.class_name.lower() != "box":
        raise RuntimeError("Expected each part to remain a Box")
    box = rt.getAnimByHandle(node.handle)
    box.width, box.length, box.height = [value * unit for value in size]
    node.pos = tuple(value * unit for value in bottom)
""")
    require(verify_parts(await run_in_max(session, pid, TABLE_MEASUREMENTS), resized) == handles,
            "Expected the same table parts after resizing")
    print("Table passed: five editable parts, exact dimensions, leg movement and result readback.")
    if check_undo:
        input("Use Undo once in 3ds Max, then press Enter here: ")
        require(verify_parts(await run_in_max(session, pid, TABLE_MEASUREMENTS), initial) == handles,
                "Expected the same table parts after undo")
        print("One-step undo verified.")


async def smoke(args, code, stdio, base_url):
    async with httpx.AsyncClient(base_url=base_url, headers={"Origin": args.origin}, timeout=150, trust_env=False) as client:
        response = await client.post("/pair", json={"code": code})
        response.raise_for_status()
        pair = response.json()
        nonce = secrets.token_hex(32)
        check = await client.get("/health", params={"device_id": pair["device_id"], "nonce": nonce})
        check.raise_for_status()
        key = hashlib.sha256(("3dsmax-mcp:health-key:v1:" + pair["token"]).encode("ascii")).digest()
        expected = hmac.digest(key, bytes.fromhex(nonce), "sha256").hex()
        require(hmac.compare_digest(check.json()["proof"], expected), "Local service identity check failed")
        client.headers["Authorization"] = "Bearer " + pair["token"]
        async with streamable_http_client(base_url + "/mcp", http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                snapshot = await desktop_snapshot(session)
                compare_desktop(snapshot, stdio)
                print("Standard /mcp matches stdio initialization, tools with schemas, prompts, resources and list_max_instances.")
                if args.handshake_only:
                    return
                pids = [instance[0] for instance in snapshot["list_max_instances"]]
                pid = args.pid
                if pid is None and len(pids) == 1:
                    pid = pids[0]
                require(pid in pids, f"Select an active Max with --pid. Found {pids}")
                selected = await call(session, "select_max_instance", pid=pid)
                require(selected and selected.get("ok") is True, f"Could not select Max PID {pid}: {selected}")
                scene = await run_in_max(session, pid, SCENE_PREVIEW, image=True)
                print(f"Scene {scene['name']!r}, PID {pid}, {scene['node_count']} nodes; viewport PNG received.")
                if args.table:
                    await check_table(session, pid, args.check_undo)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", help="Exact HTTPS origin in the local allowlist")
    parser.add_argument("--port", type=int, help="Override the local HTTP port (default: [web] port or 9765)")
    parser.add_argument("--pid", type=int, help="Required if multiple Max instances are open")
    parser.add_argument("--profile", choices=("code", "full"), help="Stdio profile to compare with the running HTTP service")
    parser.add_argument("--stdio-python", help="Use the specified packaged Python executable for the stdio reference")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--handshake-only", action="store_true", help="Compare standard /mcp with stdio without reading the scene")
    mode.add_argument("--stdio-only", action="store_true", help="Validate the desktop reference without the HTTP service")
    mode.add_argument("--table", action="store_true", help="Create and resize a table in an empty, unsaved scratch scene")
    parser.add_argument("--check-undo", action="store_true", help="Prompt for Undo in Max and verify the result")
    args = parser.parse_args()
    if args.check_undo and not args.table:
        parser.error("--check-undo requires --table")
    if not args.stdio_only:
        if not args.origin:
            parser.error("--origin is required when contacting the HTTP service")
        # The documented uv invocation installs dependencies without this project.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from maxmcp.web.config import HOST, load_port

        try:
            port = args.port if args.port is not None else load_port()
        except ValueError as exc:
            parser.error(str(exc))
        if not 1 <= port <= 65535:
            parser.error("--port must be between 1 and 65535")
        base_url = f"http://{HOST}:{port}"
    stdio = asyncio.run(read_stdio(args))
    print(f"Stdio reference read: {len(stdio['tools'])} tools, {len(stdio['prompts'])} prompts, "
          f"{len(stdio['resources'])} resources.")
    if not args.stdio_only:
        asyncio.run(smoke(args, getpass.getpass("One-time pairing code from Max: ").strip(), stdio, base_url))


if __name__ == "__main__":
    main()
