"""Authenticated HTTP transport for desktop MCP."""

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
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import PairingStore
from .config import DEFAULT_PORT, HOST, auth_database, load_origins, load_port
from .desktop import DesktopSessions


class _BrowserGate:
    def __init__(self, app: ASGIApp, origins: tuple[str, ...], store: PairingStore, paths: set[str], port: int):
        self.app = app
        self.allowed_hosts = {f"{HOST}:{port}"}
        if port == 80:
            self.allowed_hosts.add(HOST)
        self.origins = frozenset(origins)
        self.store = store
        self.paths = paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        origins = headers.getlist("origin")
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0] not in self.allowed_hosts or len(origins) != 1 or origins[0] not in self.origins:
            await _reply({"error": "Website origin or local address is not allowed"}, 403)(scope, receive, send)
            return

        if scope["method"] == "OPTIONS" and scope["path"] not in self.paths:
            await _reply({"error": "Not found"}, 404)(scope, receive, send)
            return

        if scope["path"] == "/mcp" and scope["method"] != "OPTIONS":
            auth = headers.getlist("authorization")
            scheme, _, token = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
            device_id = None
            if scheme.lower() == "bearer":
                device_id = await anyio.to_thread.run_sync(self.store.authenticate, origins[0], token)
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


def create_app(
    origins: tuple[str, ...],
    store: PairingStore,
    *,
    port: int = DEFAULT_PORT,
    desktop_sessions: DesktopSessions | None = None,
) -> ASGIApp:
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

    desktop = desktop_sessions if desktop_sessions is not None else DesktopSessions(paired_devices=store.paired_devices)

    @asynccontextmanager
    async def lifespan(app):
        async with desktop.run():
            yield

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/pair", pair, methods=["POST"]),
        Route("/mcp", desktop, methods=["GET", "POST", "DELETE"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    cors = CORSMiddleware(
        app,
        allow_origins=list(origins),
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Mcp-Protocol-Version", "Mcp-Session-Id", "Last-Event-ID"],
        expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
    )
    return _BrowserGate(cors, origins, store, {route.path for route in routes}, port)


def serve(
    sockets: list[socket.socket] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    origins = load_origins()
    if not origins:
        raise ValueError("No HTTPS origins configured in [web] allowed_origins")
    port = sockets[0].getsockname()[1] if sockets else load_port()
    app = create_app(origins, PairingStore(auth_database()), port=port)
    server = uvicorn.Server(uvicorn.Config(
        app, host=HOST, port=port, proxy_headers=False, access_log=False, timeout_graceful_shutdown=5,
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
