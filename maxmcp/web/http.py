"""Browser HTTP transport for desktop MCP."""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import DEFAULT_PORT, HOST, load_origins, load_port
from .desktop import DesktopSessions


class _BrowserGate:
    def __init__(self, app: ASGIApp, origins: tuple[str, ...], paths: set[str], port: int):
        self.app = app
        self.allowed_hosts = {f"{HOST}:{port}"}
        if port == 80:
            self.allowed_hosts.add(HOST)
        self.origins = frozenset(origins)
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

        scope.setdefault("state", {})["browser_origin"] = origins[0]

        await self.app(scope, receive, send)


def _reply(payload: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status, headers={"Cache-Control": "no-store"})


def create_app(
    origins: tuple[str, ...],
    *,
    port: int = DEFAULT_PORT,
    desktop_sessions: DesktopSessions | None = None,
) -> ASGIApp:
    async def health(_request: Request) -> JSONResponse:
        return _reply({"service": "3dsmax-mcp", "transport": "streamable-http", "version": 3})

    desktop = desktop_sessions if desktop_sessions is not None else DesktopSessions()

    @asynccontextmanager
    async def lifespan(app):
        async with desktop.run():
            yield

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/mcp", desktop, methods=["GET", "POST", "DELETE"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    cors = CORSMiddleware(
        app,
        allow_origins=list(origins),
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Mcp-Protocol-Version", "Mcp-Session-Id", "Last-Event-ID"],
        expose_headers=["Mcp-Session-Id"],
    )
    return _BrowserGate(cors, origins, {route.path for route in routes}, port)


def serve(
    sockets: list[socket.socket] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    origins = load_origins()
    if not origins:
        raise ValueError("No origins configured in [web] allowed_origins")
    port = sockets[0].getsockname()[1] if sockets else load_port()
    app = create_app(origins, port=port)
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
    parser.add_argument("command", choices=("serve",))
    parser.parse_args(argv)
    try:
        if os.name == "nt":
            from .lifecycle import run_service

            return run_service(serve)
        serve()
    except (OSError, ValueError) as exc:
        print(f"3dsmax-mcp: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
