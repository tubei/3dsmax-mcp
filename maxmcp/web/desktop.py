"""Give each authenticated Streamable HTTP session its own desktop MCP process."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from uuid import uuid4

import anyio
from anyio.abc import TaskGroup
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.streamable_http import StreamableHTTPServerTransport
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from mcp.types import ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

logger = logging.getLogger(__name__)
_REVOCATION_POLL_INTERVAL = 5


def _desktop_process() -> StdioServerParameters:
    package_root = Path(__file__).resolve().parents[2]
    # An isolated child can still import the active checkout when it is not installed.
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); from maxmcp.server import main; main()"
    return StdioServerParameters(
        command=sys.executable, args=["-I", "-c", bootstrap, str(package_root)], env=os.environ.copy(),
    )


def _error(status: int, message: str, request_id: int | str | None = None) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": message}},
        status,
    )


def _progress_token(message: JSONRPCRequest) -> int | str | None:
    meta = (message.params or {}).get("_meta")
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    return token if type(token) in (int, str) else None


@dataclass
class _Session:
    owner: str
    transport: StreamableHTTPServerTransport
    ready: anyio.Event = field(default_factory=anyio.Event)
    startup_scope: anyio.CancelScope | None = None
    failure: tuple[int, str] | None = None
    initial_reply: JSONRPCMessage | None = None
    last_activity: float = field(default_factory=monotonic)
    active_ids: dict[str, anyio.Event] = field(default_factory=dict)
    progress: dict[int | str, int | str] = field(default_factory=dict)
    closing: bool = False


class DesktopSessions:
    def __init__(
        self,
        parameters: StdioServerParameters | None = None,
        *,
        idle_timeout: float = 1800,
        startup_timeout: float = 15,
        max_sessions: int = 16,
        paired_devices: Callable[[], set[str]] | None = None,
    ):
        self.parameters = parameters if parameters is not None else _desktop_process()
        self.idle_timeout = idle_timeout
        self.startup_timeout = startup_timeout
        self.max_sessions = max_sessions
        self.paired_devices = paired_devices
        self._sessions: dict[str, _Session] = {}
        self._workers: TaskGroup | None = None

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        async with anyio.create_task_group() as workers:
            self._workers = workers
            async with anyio.create_task_group() as background:
                background.start_soon(self._reap_idle)
                try:
                    yield
                finally:
                    self._workers = None
                    background.cancel_scope.cancel()
                    # Closing the transports allows stdio_client to close the
                    # child's stdin and reap it with its usual shutdown sequence.
                    with anyio.CancelScope(shield=True):
                        for session in list(self._sessions.values()):
                            await self._close(session)

    async def _reap_idle(self) -> None:
        interval = min(60, self.idle_timeout / 2)
        if self.paired_devices is not None:
            interval = min(interval, _REVOCATION_POLL_INTERVAL)
        while True:
            await anyio.sleep(interval)
            sessions = list(self._sessions.values())
            authorized = None
            if self.paired_devices is not None and sessions:
                try:
                    authorized = await anyio.to_thread.run_sync(self.paired_devices)
                except Exception:
                    logger.exception("Could not check browser pairing status")
                    authorized = set()
            now = monotonic()
            for session in sessions:
                revoked = authorized is not None and session.owner not in authorized
                idle = session.ready.is_set() and not session.active_ids and now - session.last_activity >= self.idle_timeout
                if revoked or idle:
                    await self._close(session)

    async def _close(self, session: _Session) -> None:
        if not session.closing:
            session.closing = True
            if session.startup_scope is not None:
                session.startup_scope.cancel()
            await session.transport.terminate()

    async def _start(self, session_id: str, session: _Session, initialization: JSONRPCMessage) -> None:
        try:
            async with session.transport.connect() as (http_reader, http_writer):
                if session.closing:
                    return
                async with stdio_client(self.parameters) as (child_reader, child_writer):
                    try:
                        if session.closing:
                            return
                        with anyio.CancelScope() as startup_scope:
                            session.startup_scope = startup_scope
                            with anyio.fail_after(self.startup_timeout):
                                await child_writer.send(SessionMessage(initialization))
                                first = await child_reader.receive()
                        if startup_scope.cancel_called:
                            return
                        if (not isinstance(first, SessionMessage)
                                or not isinstance(first.message.root, (JSONRPCResponse, JSONRPCError))
                                or first.message.root.id != initialization.root.id):
                            raise ValueError("Invalid response from desktop MCP initialization")
                    except TimeoutError:
                        session.failure = (504, "Desktop MCP initialization timed out")
                        session.ready.set()
                        return
                    except (anyio.EndOfStream, ValueError, anyio.BrokenResourceError, anyio.ClosedResourceError):
                        session.failure = (502, "Desktop MCP exited or failed to initialize")
                        session.ready.set()
                        return
                    finally:
                        session.startup_scope = None

                    session.initial_reply = first.message
                    session.last_activity = monotonic()
                    session.ready.set()
                    async with anyio.create_task_group() as relay:
                        async def to_child() -> None:
                            try:
                                async for message in http_reader:
                                    if isinstance(message, Exception):
                                        raise message
                                    root = message.message.root
                                    if isinstance(root, JSONRPCRequest):
                                        outstanding.add(root.id)
                                    await child_writer.send(message)
                            except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError):
                                pass
                            finally:
                                relay.cancel_scope.cancel()

                        async def to_http() -> None:
                            try:
                                async for message in child_reader:
                                    if isinstance(message, Exception):
                                        raise message
                                    root = message.message.root
                                    if isinstance(root, (JSONRPCResponse, JSONRPCError)):
                                        outstanding.discard(root.id)
                                    # Stdio carries progress tokens but no HTTP transport
                                    # metadata. Restore progress routing for open POSTs.
                                    if isinstance(root, JSONRPCNotification) and root.method == "notifications/progress":
                                        token = (root.params or {}).get("progressToken")
                                        related = session.progress.get(token) if type(token) in (int, str) else None
                                        if related is not None:
                                            message.metadata = ServerMessageMetadata(related_request_id=related)
                                    await http_writer.send(message)
                            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                                pass
                            else:
                                if not session.closing:
                                    session.failure = (502, "Desktop MCP process disconnected")
                                    # Let an established POST consume its RPC error before
                                    # terminating the transport and closing the event stream.
                                    with anyio.move_on_after(1):
                                        for request_id in tuple(outstanding):
                                            completion = session.active_ids.get(str(request_id))
                                            await http_writer.send(SessionMessage(JSONRPCMessage(JSONRPCError(
                                                jsonrpc="2.0", id=request_id,
                                                error=ErrorData(code=-32603, message=session.failure[1]),
                                            ))))
                                            if completion is not None:
                                                await completion.wait()
                            finally:
                                relay.cancel_scope.cancel()

                        outstanding: set[int | str] = set()
                        relay.start_soon(to_child)
                        relay.start_soon(to_http)
        except Exception:
            logger.exception("Desktop MCP session stopped")
            if not session.ready.is_set():
                session.failure = (502, "Could not start desktop MCP process")
        finally:
            session.ready.set()
            with anyio.CancelScope(shield=True):
                await self._close(session)
            self._sessions.pop(session_id, None)

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        workers = self._workers
        if workers is None:
            await _error(503, "Desktop MCP session manager unavailable")(scope, receive, send)
            return
        owner = scope.get("state", {}).get("device_id")
        if not owner:
            await _error(401, "Browser is not paired")(scope, receive, send)
            return

        request = Request(scope, receive)
        headers = request.headers
        session_ids = headers.getlist("mcp-session-id")
        session = None
        if session_ids:
            if len(session_ids) == 1:
                session = self._sessions.get(session_ids[0])
            if session is None or session.owner != owner or session.closing or session.failure:
                await _error(404, "Unknown or expired desktop MCP session")(scope, receive, send)
                return

        message = None
        if request.method == "POST":
            body = await request.body()
            try:
                message = JSONRPCMessage.model_validate_json(body)
            except ValidationError:
                pass

            downstream = receive
            sent_body = False

            async def replay() -> dict:
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await downstream()

            receive = replay

        root = message.root if message else None
        initializing = isinstance(root, JSONRPCRequest) and root.method == "initialize"
        if session is None:
            if not initializing:
                await _error(400, "Initialize a desktop MCP session first")(scope, receive, send)
                return
            if headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
                await _error(415, "Expected application/json", root.id)(scope, receive, send)
                return
            accepted = {value.split(";", 1)[0].strip() for value in headers.get("accept", "").split(",")}
            if not {"application/json", "text/event-stream"}.issubset(accepted):
                await _error(406, "Accept must include application/json and text/event-stream", root.id)(
                    scope, receive, send,
                )
                return
            if len(self._sessions) >= self.max_sessions:
                await _error(503, "Too many desktop MCP sessions", root.id)(scope, receive, send)
                return
            session_id = uuid4().hex
            session = _Session(owner, StreamableHTTPServerTransport(
                mcp_session_id=session_id,
                is_json_response_enabled=False,
            ))
            self._sessions[session_id] = session
            workers.start_soon(self._start, session_id, session, message)
            keep_session = False
            disconnected = False
            try:
                async with anyio.create_task_group() as waiters:
                    async def watch_disconnect() -> None:
                        nonlocal disconnected
                        if (await downstream())["type"] == "http.disconnect":
                            disconnected = True
                            waiters.cancel_scope.cancel()

                    waiters.start_soon(watch_disconnect)
                    with anyio.move_on_after(self.startup_timeout + 0.5):
                        await session.ready.wait()
                    waiters.cancel_scope.cancel()

                if disconnected:
                    return
                if not session.ready.is_set():
                    await _error(504, "Desktop MCP initialization timed out", root.id)(scope, receive, send)
                    return
                if session.failure:
                    await _error(*session.failure, root.id)(scope, receive, send)
                    return

                # Both JSON and SSE responses are valid for Streamable HTTP. The
                # initialization result is already available before we send headers.
                reply = session.initial_reply
                initialized = isinstance(reply.root, JSONRPCResponse)
                response_headers = {"Mcp-Session-Id": session_id} if initialized else {}
                response = JSONResponse(reply.model_dump(mode="json", by_alias=True, exclude_none=True),
                                        headers=response_headers)
                await response(scope, receive, send)
                keep_session = initialized
            finally:
                if not keep_session:
                    with anyio.CancelScope(shield=True):
                        await self._close(session)
            return
        elif initializing:
            await _error(400, "The desktop MCP session is already initialized", root.id)(scope, receive, send)
            return

        request_id = str(root.id) if isinstance(root, JSONRPCRequest) else None
        progress_token = _progress_token(root) if isinstance(root, JSONRPCRequest) else None
        if request_id is not None and (
            request_id in session.active_ids or progress_token in session.progress
        ):
            await _error(409, "Request ID or progress token is already active", root.id)(scope, receive, send)
            return
        if request_id is not None:
            session.active_ids[request_id] = anyio.Event()
        if progress_token is not None:
            session.progress[progress_token] = root.id
        if request.method != "GET":
            session.last_activity = monotonic()
        try:
            await session.transport.handle_request(scope, receive, send)
        finally:
            if request_id is not None:
                session.active_ids.pop(request_id).set()
            if progress_token is not None:
                session.progress.pop(progress_token, None)
            if request.method != "GET":
                session.last_activity = monotonic()

    __call__ = handle
