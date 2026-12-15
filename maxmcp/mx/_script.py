"""Run one mx script: captured print(), a `result` variable, the tool-call trace and a time limit.

Shared by run_python in the MCP server and by maxmcp.inmax inside 3ds Max, so a script
behaves the same wherever it runs.
"""

from __future__ import annotations

import contextlib
import ctypes
import threading
import time
import traceback
from typing import Any, Callable, ContextManager

from . import _runtime
from ._node import Node
from ._runtime import MaxToolError

OUTPUT_LIMIT = 20_000
TRACE_LIMIT = 100
WARNING_LIMIT = 20


def refused(code: str, message: str, **details: Any) -> dict[str, Any]:
    """A failure before user code started."""
    return {"status": "error", "code": code, "error": message,
            "details": {**details, "dispatched": False, "side_effects": "none"}}


def syntax_error(exc: SyntaxError) -> dict[str, Any]:
    return refused("BAD_PARAM", f"SyntaxError: {exc.msg} (line {exc.lineno})",
                   line=exc.lineno, source=(exc.text or "").rstrip())


def plain(value: Any, depth: int = 0) -> Any:
    """A JSON-safe copy of a script's result; Nodes become {name, handle}."""
    if depth > 20:
        return repr(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Node):
        return {"name": value.name, "handle": value.handle}
    if type(value).__module__ == "_mx" and type(value).__name__ == "Node":
        try:
            return {"name": value.name, "handle": value.handle}
        except Exception:  # noqa: BLE001 - a deleted sdk node
            return repr(value)
    if isinstance(value, dict):
        return {str(k): plain(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(v, depth + 1) for v in value]
    return repr(value)


class _Interrupter:
    """Raise TimeoutError in the script thread after the deadline, never inside a tool call."""

    def __init__(self, thread_id: int, run: Any, deadline: float):
        self.thread_id, self.run, self.deadline = thread_id, run, deadline
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._watch, daemon=True)

    def _watch(self) -> None:
        while not self.done.wait(min(0.25, max(0.0, self.deadline - time.monotonic()))):
            if time.monotonic() >= self.deadline and not self.run.in_call:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self.thread_id), ctypes.py_object(TimeoutError))
                return

    def __enter__(self) -> "_Interrupter":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.done.set()


def execute(
    code: str,
    namespace: dict[str, Any],
    timeout_s: float,
    *,
    transaction: Callable[[], ContextManager[Any]] | None = None,
    server: bool = False,
) -> dict[str, Any]:
    """Run `code` in `namespace`, whose print() this replaces. Returns the run_python reply.

    transaction() wraps the run, e.g. one undo step that rolls back when the script raises;
    it must re-raise the script's exception.
    server=True identifies the server namespace where scene operations are traced by mx.
    """
    if not code.strip():
        return refused("BAD_PARAM", "code is empty")
    printed: list[str] = []
    size = 0

    def capture_print(*values: Any, sep: str = " ", end: str = "\n", **_: Any) -> None:
        nonlocal size
        text = sep.join(str(v) for v in values) + end
        if size < OUTPUT_LIMIT:
            printed.append(text[: OUTPUT_LIMIT - size])
        size += len(text)

    builtins_ = namespace.get("__builtins__")
    if isinstance(builtins_, dict):
        builtins_["print"] = capture_print
    namespace["print"] = capture_print

    try:
        compiled = compile(code, "<script>", "exec")
    except SyntaxError as exc:
        return syntax_error(exc)

    timeout_s = max(1.0, min(float(timeout_s), 3600.0))
    run = _runtime.begin_run(time.monotonic() + timeout_s)

    def report() -> dict[str, Any]:
        output = "".join(printed)
        if size > OUTPUT_LIMIT:
            output += f"\n... output truncated ({size} characters printed)"
        summary: dict[str, Any] = {"output": output, "calls": run.trace[:TRACE_LIMIT]}
        if len(run.trace) > TRACE_LIMIT:
            summary["calls_total"] = len(run.trace)
        if run.warnings:
            summary["warnings"] = run.warnings[:WARNING_LIMIT]
        if run.images:
            summary["images"] = list(run.images)
        return summary

    dispatched = False
    try:
        with (transaction or contextlib.nullcontext)(), _Interrupter(threading.get_ident(), run, run.deadline):
            dispatched = True
            exec(compiled, namespace)
            # Serializing result can invoke Python code such as __repr__. Keep that in the
            # script's undo step and deadline, with any tool calls recorded in its trace.
            result = {"result": plain(namespace["result"])} if "result" in namespace else {}
    except BaseException as exc:  # noqa: BLE001 - report every script failure, including the timeout
        if isinstance(exc, KeyboardInterrupt):
            raise
        frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "<script>"]
        line = frames[-1].lineno if frames else None
        lines = code.splitlines()
        source = lines[line - 1].strip() if line and line <= len(lines) else ""
        timed_out = isinstance(exc, TimeoutError)
        try:
            text = str(exc)
        except Exception:  # noqa: BLE001 - a script-defined __str__ can fail too
            text = ""
        if timed_out and not text:
            text = f"time limit of {timeout_s:g} s reached"
        details: dict[str, Any] = {}
        tool_error: dict[str, Any] = {"code": "SCRIPT_TIMEOUT" if timed_out else "SCRIPT_ERROR"}
        if isinstance(exc, MaxToolError):
            nested = exc.details if isinstance(exc.details, dict) else {}
            details = {**nested, "tool": exc.tool, "code": exc.code, "hint": exc.hint}
            tool_error = {"code": exc.code, "retryable": exc.retryable, "hint": exc.hint}
        if isinstance(exc, SystemExit):
            # sys.exit(), exit(), or quitMax, which pymxs raises as SystemExit. It never leaves
            # here: whatever runs the script would answer it by ending the process on the spot,
            # and inside 3ds Max that is exit() with no shutdown.
            text = text or "0"
            details["hint"] = ("A script cannot end the process it runs in. After quitMax, 3ds Max "
                               "closes by itself once the script has returned.")
        message = f"{type(exc).__name__}: {text}" + (f" (script line {line})" if line else "")
        details.update(line=line, source=source, **report())
        details = plain(details)
        tool_error = plain(tool_error)
        # Formatting the exception can itself make tool calls.
        no_effects = not dispatched or (server and not timed_out and run.read_only)
        if isinstance(exc, MaxToolError) and not no_effects:
            earlier_dispatch = run.possible_dispatches > int(exc._may_have_dispatched)
            not_sent = details.get("request_sent") is False
            if earlier_dispatch and not_sent:
                details["tool_request_sent"] = details.pop("request_sent")
            # The last request may be a refused readback after a write in the same tool.
            if earlier_dispatch or (not_sent and exc._may_have_dispatched):
                details["repeat_safe"] = False
                tool_error["retryable"] = False
        details.update(dispatched=dispatched, side_effects="none" if no_effects else "unknown")
        return {"status": "error", "error": message, **tool_error, "details": details}
    finally:
        _runtime.end_run()

    return {**report(), **result}
