"""Manage the lifespan of the Windows loopback service independently of stdio."""

from __future__ import annotations

import argparse
import errno
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from ..core.process_health import process_gone, process_start_time
from .config import HOST, load_port


def _runtime_directory() -> Path:
    from .config import runtime_directory

    directory = runtime_directory()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _write_record(path: Path, **data: int | str) -> None:
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data), encoding="utf-8")
        # Another process can briefly prevent replacement by reading the old
        # record with Windows' default file-sharing flags.
        for attempt in range(3):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.02)
    finally:
        temporary.unlink(missing_ok=True)


def _read_record(path: Path) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def live_max_pids(directory: Path) -> list[int]:
    pids = []
    for path in directory.glob("max-*.json"):
        record = _read_record(path)
        pid, started = record.get("pid"), record.get("started")
        if type(pid) is not int or pid <= 0 or type(started) is not int or started <= 0:
            continue
        if process_gone(pid, started):
            # A reused PID could concurrently register through its launcher.
            # The filename includes the start time so each incarnation owns its record.
            path.unlink(missing_ok=True)
        else:
            pids.append(pid)
    return sorted(pids)


@contextmanager
def _service_lock(directory: Path):
    import msvcrt

    # This Windows byte-range lock works across sessions and is released on crash.
    # The file persists so every process always attempts to lock the same handle target.
    with (directory / "service.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
            yield False
        else:
            try:
                yield True
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def bind_loopback(port: int | None = None) -> socket.socket:
    if port is None:
        port = load_port()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, port))
        listener.listen()
    except OSError:
        listener.close()
        raise
    return listener


def run_service(serve) -> int:
    """Run the HTTP server while a registered Max instance is alive."""
    directory = _runtime_directory()
    record = directory / "service.json"
    with _service_lock(directory) as acquired:
        if not acquired:
            return 0
        if not live_max_pids(directory):
            return 1
        try:
            port = load_port()
        except (OSError, ValueError) as exc:
            _write_record(record, status="error", detail=str(exc))
            return 1
        try:
            listener = bind_loopback(port)
        except OSError as exc:
            _write_record(record, status="error", detail=f"Port {port} could not be reserved: {exc}")
            return 1

        try:
            _write_record(record, status="running", pid=os.getpid(), port=port)
            empty_since = None

            def stop_requested() -> bool:
                nonlocal empty_since
                if live_max_pids(directory):
                    empty_since = None
                    return False
                now = time.monotonic()
                if empty_since is None:
                    empty_since = now
                    return False
                if now - empty_since < 2:
                    return False
                _write_record(record, status="stopping")
                # A launcher which registered before this marker is visible here.
                # A later launcher sees the marker and waits for the lock to clear.
                if live_max_pids(directory):
                    _write_record(record, status="running", pid=os.getpid(), port=port)
                    empty_since = None
                    return False
                return True

            with listener:
                serve(sockets=[listener], stop_requested=stop_requested)
        except (OSError, ValueError, RuntimeError) as exc:
            _write_record(record, status="error", detail=str(exc))
            return 1
        else:
            _write_record(record, status="stopped")
    return 0


def _status(directory: Path) -> str:
    from .config import load_origins

    if not load_origins():
        return "Web access is disabled. Set [web] allowed_origins in mcp_config.ini to enable it."
    with _service_lock(directory) as acquired:
        record = _read_record(directory / "service.json")
        if not acquired:
            if record.get("status") == "running":
                if "port" in record:
                    return f"Web service listening at http://{HOST}:{record['port']}/mcp"
                return "Web service is running."
            if record.get("status") == "stopping":
                return "Web service is stopping."
            return "Web service is starting."
        if record.get("status") == "error":
            return str(record.get("detail"))
        return "Web service is stopped."


def _ensure(directory: Path, pid: int) -> None:
    from .config import load_origins

    if not load_origins():
        return
    started = process_start_time(pid)
    if started is None:
        raise ValueError("Cannot identify the requesting 3ds Max process.")
    _write_record(directory / f"max-{pid}-{started}.json", pid=pid, started=started)
    record = directory / "service.json"
    while not process_gone(pid, started):
        with _service_lock(directory) as acquired:
            if acquired:
                # The service, not this launcher, owns the lifetime lock.
                _write_record(record, status="starting")
                break
            if _read_record(record).get("status") != "stopping":
                return
        time.sleep(0.25)
    else:
        return
    # Also works for install.py launched from an uninstalled source checkout.
    package_root = Path(__file__).resolve().parents[2]
    bootstrap = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('maxmcp.web.http',run_name='__main__')"
    with (directory / "service.log").open("ab") as log:
        subprocess.Popen(
            [sys.executable, "-I", "-c", bootstrap, str(package_root), "serve"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("ensure").add_argument("pid", type=int)
    args = parser.parse_args()
    if sys.platform != "win32":
        print("The Max launcher is available on Windows.", file=sys.stderr)
        return 1
    try:
        directory = _runtime_directory()
        if args.command == "status":
            print(_status(directory))
        else:
            _ensure(directory, args.pid)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
