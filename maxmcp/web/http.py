"""Authenticated HTTP transport for desktop MCP and scene-bound box operations."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sqlite3
import sys
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.utilities.types import Image
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import CODE_TTL_SECONDS, PairingStore
from .config import HOST, PORT, auth_database, load_origins
from .desktop import DesktopSessions
from .schema import BoxEdits, NodeHandle, OperationID


class _BrowserGate:
    def __init__(self, app: ASGIApp, origins: tuple[str, ...], store: PairingStore):
        self.app = app
        self.origins = frozenset(origins)
        self.store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        origins = headers.getlist("origin")
        if headers.getlist("host") != [f"{HOST}:{PORT}"] or len(origins) != 1 or origins[0] not in self.origins:
            await _reply({"error": "Website origin or local address is not allowed"}, 403)(scope, receive, send)
            return

        if scope["path"] in ("/mcp", "/scene/mcp") and scope["method"] != "OPTIONS":
            auth = headers.getlist("authorization")
            scheme, _, token = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
            device_id = None
            if scheme.lower() == "bearer":
                device_id = await anyio.to_thread.run_sync(
                    self.store.authenticate, origins[0], token, scope["path"] == "/mcp",
                )
            if device_id is None:
                response = _reply({"error": "Pair this browser in 3ds Max to use this endpoint"}, 401)
                response.headers["WWW-Authenticate"] = "Bearer"
                response.headers["Access-Control-Allow-Origin"] = origins[0]
                response.headers["Vary"] = "Origin"
                await response(scope, receive, send)
                return
            scope.setdefault("state", {})["device_id"] = device_id

        await self.app(scope, receive, send)


def _reply(payload: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status, headers={"Cache-Control": "no-store"})


def _register_tools(mcp: FastMCP, operations_factory: Callable[[str], Any]) -> None:
    async def run(ctx: Context, method: str, *args: Any) -> Any:
        device_id = ctx.request_context.request.state.device_id

        def dispatch() -> Any:
            operations = operations_factory(device_id)
            return getattr(operations, method)(*args)

        try:
            return await anyio.to_thread.run_sync(dispatch)
        except (ValueError, RuntimeError) as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    async def list_max_instances(ctx: Context) -> dict[str, Any]:
        """Find available 3ds Max windows."""
        return await run(ctx, "instances")

    @mcp.tool()
    async def bind_scene(pid: NodeHandle, ctx: Context) -> dict[str, Any]:
        """Bind a conversation to the current scene in the selected Max process."""
        return await run(ctx, "bind", pid)

    @mcp.tool()
    async def query_scene(binding: str, ctx: Context) -> dict[str, Any]:
        """Read a bound scene. size_mm is the world bounding-box size; box_size_mm is a Box's local size."""
        return await run(ctx, "query", binding)

    @mcp.tool()
    async def capture_viewport(binding: str, ctx: Context) -> Image:
        """Return a screenshot of the bound scene's viewport."""
        return await run(ctx, "capture", binding)

    @mcp.tool()
    async def apply_scene_edits(
        binding: str, operation_id: OperationID, edits: BoxEdits, ctx: Context,
    ) -> dict[str, Any]:
        """Apply a batch of box edits as one Max undo step and return measured results.

        update_box operates on a built-in Box without modifiers and requires a size, a position, or both.
        size_mm sets the intrinsic Box dimensions along its local axes; transforms can affect world bounds.
        Use one unique operation ID for each write. When reconnecting, query that same ID before taking
        further action. Resubmitting the same ID with identical binding and edits returns its prior status.
        """
        return await run(ctx, "apply", binding, operation_id, [edit.model_dump(exclude_unset=True) for edit in edits])

    @mcp.tool()
    async def get_operation_status(binding: str, operation_id: OperationID, ctx: Context) -> dict[str, Any]:
        """Read the recorded outcome before taking further action after a disconnect."""
        return await run(ctx, "status", binding, operation_id)


def _web_operations(device_id: str) -> Any:
    from .operations import WebOperations

    return WebOperations(device_id)


def create_app(
    origins: tuple[str, ...],
    store: PairingStore,
    operations_factory: Callable[[str], Any] = _web_operations,
    *,
    desktop_sessions: DesktopSessions | None = None,
) -> ASGIApp:
    mcp = FastMCP(
        "3dsmax-mcp",
        host=HOST,
        port=PORT,
        streamable_http_path="/scene/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"{HOST}:{PORT}"],
            allowed_origins=list(origins),
        ),
    )
    _register_tools(mcp, operations_factory)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        identity = {"service": "3dsmax-mcp", "transport": "streamable-http", "version": 2}
        device_id = request.query_params.get("device_id")
        nonce = request.query_params.get("nonce")
        if device_id is None and nonce is None:
            return _reply(identity)
        if device_id is None or nonce is None:
            return _reply({"error": "Both device_id and nonce are required"}, 400)
        proof = await anyio.to_thread.run_sync(
            store.prove_identity, request.headers["origin"], device_id, nonce,
        )
        return _reply({**identity, "proof": proof}) if proof else _reply({"error": "Unknown device"}, 401)

    @mcp.custom_route("/pair", methods=["POST"])
    async def pair(request: Request) -> JSONResponse:
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return _reply({"error": "Expected application/json"}, 415)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 512:
                return _reply({"error": "Pairing request is too large"}, 413)
            body.extend(chunk)
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return _reply({"error": "Invalid pairing request"}, 400)
        if not isinstance(data, dict) or not isinstance(data.get("code"), str):
            return _reply({"error": "Expected a six-digit pairing code"}, 400)
        origin = request.headers["origin"]
        token = await anyio.to_thread.run_sync(store.redeem, origin, data["code"])
        if token is None:
            return _reply({"error": "Invalid or expired pairing code"}, 401)
        device_id = await anyio.to_thread.run_sync(store.authenticate, origin, token)
        if device_id is None:
            return _reply({"error": "Pairing was revoked"}, 401)
        return _reply({"token": token, "token_type": "Bearer", "device_id": device_id})

    scene_app = mcp.streamable_http_app()
    desktop = desktop_sessions if desktop_sessions is not None else DesktopSessions(paired_devices=store.paired_devices)

    @asynccontextmanager
    async def lifespan(app):
        async with desktop.run(), mcp.session_manager.run():
            yield

    app = Starlette(routes=[
        Route("/mcp", desktop, methods=["GET", "POST", "DELETE"]),
        Mount("/", scene_app),
    ], lifespan=lifespan)
    cors = CORSMiddleware(
        app,
        allow_origins=list(origins),
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Mcp-Protocol-Version", "Mcp-Session-Id", "Last-Event-ID"],
        expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
    )
    return _BrowserGate(cors, origins, store)


def serve(
    sockets: list[socket.socket] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    origins = load_origins()
    if not origins:
        raise ValueError("No HTTPS origins configured in [web] allowed_origins")
    app = create_app(origins, PairingStore(auth_database()))
    server = uvicorn.Server(uvicorn.Config(
        app, host=HOST, port=PORT, proxy_headers=False, access_log=False, timeout_graceful_shutdown=5,
    ))

    async def watch_stop() -> None:
        while not stop_requested():
            await asyncio.sleep(1)
        server.should_exit = True

    async def run() -> None:
        watcher = asyncio.create_task(watch_stop()) if stop_requested is not None else None
        try:
            await server.serve(sockets=sockets)
        finally:
            if watcher is not None:
                watcher.cancel()

    asyncio.run(run())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage browser access to 3ds Max")
    parser.add_argument("command", choices=("serve", "pair-code", "revoke-all"))
    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            if os.name == "nt":
                from .lifecycle import run_service

                return run_service(serve)
            serve()
        elif args.command == "pair-code":
            if not load_origins():
                raise ValueError("No HTTPS origins configured in [web] allowed_origins")
            print(PairingStore(auth_database()).issue_code())
        else:
            PairingStore(auth_database()).revoke_all()
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"3dsmax-mcp: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
