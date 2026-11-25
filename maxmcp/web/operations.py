"""Scene bindings and durable operation receipts for paired browsers."""

from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
from threading import Lock
from uuid import uuid4

from .config import runtime_directory
from .schema import box_edits_adapter

# In-flight ownership ends even if persisting the final response fails. A stored
# reservation without a live worker is ambiguous until Max supplies its receipt.
_active_ids: set[str] = set()
_active_lock = Lock()


class RejectedEdit(ValueError):
    """The bridge rejected this operation before committing a scene change."""


def _dispatch(pid: int, payload: dict) -> dict:
    # The pipe implementation loads Win32 on import. The web protocol and store
    # can also be exercised from a development workstation without 3ds Max.
    from ..core.max_client import MaxBridgeError, MaxClient, _bridge_error_code, expect_pid

    client = MaxClient(transport="pipe")
    try:
        try:
            client.select_max_instance(pid)
        except (ConnectionError, TimeoutError) as exc:
            raise RejectedEdit(str(exc)) from exc
        with expect_pid(pid):
            response = client.send_command(json.dumps(payload, allow_nan=False), cmd_type="native:web_scene")
    except MaxBridgeError as exc:
        # The web handler validates before applying and cancels its hold on failure.
        # Generic transport or response parsing errors do not prove rollback.
        if _bridge_error_code(exc) == "WEB_REJECTED":
            raise RejectedEdit(exc.bridge_message) from exc
        raise
    finally:
        client.release_max_instance()
    result = json.loads(response["result"])
    if not isinstance(result, dict):
        raise ValueError("Invalid response from the web scene bridge")
    return result


def _read_capture(result: dict):
    from mcp.server.fastmcp.utilities.types import Image

    encoded = result.get("png_base64")
    # Native capture bounds its PNG to 6 MiB before base64 encoding.
    if not isinstance(encoded, str) or not 0 < len(encoded) <= 8 * 1024 * 1024:
        raise ValueError("Missing or oversized viewport PNG")
    data = base64.b64decode(encoded, validate=True)
    if not data.startswith(bytes.fromhex("89504e470d0a1a0a")):
        raise ValueError("Invalid viewport PNG")
    return Image(data=data, format="png")


class WebOperations:
    def __init__(self, device_id: str, *, database: Path | None = None, dispatch=_dispatch):
        if not device_id:
            raise ValueError("A paired device is required")
        self.owner = device_id
        if database is None:
            database = runtime_directory() / "operations.sqlite3"
        self.database = database
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.dispatch = dispatch
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS bindings (
                    binding TEXT PRIMARY KEY, owner TEXT NOT NULL, pid INTEGER NOT NULL,
                    instance TEXT NOT NULL, epoch INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operations (
                    owner TEXT NOT NULL, operation_id TEXT NOT NULL, binding TEXT NOT NULL,
                    digest TEXT NOT NULL, receipt_id TEXT NOT NULL,
                    state TEXT NOT NULL, result TEXT, PRIMARY KEY (owner, operation_id)
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def instances(self) -> dict:
        from ..core.max_client import MaxClient

        instances = MaxClient(transport="pipe").list_max_instances()["instances"]
        return {"instances": [{key: instance[key] for key in ("pid", "window", "default") if key in instance}
                              for instance in instances]}

    def bind(self, pid: int) -> dict:
        if type(pid) is not int or not 0 < pid <= 0xffffffff:
            raise ValueError("Expected a positive Windows process ID")
        scene = self.dispatch(pid, {"action": "bind"})
        token, epoch = scene["instance_token"], scene["scene_epoch"]
        if scene["process_id"] != pid or not isinstance(token, str) or not token or type(epoch) is not int:
            raise ValueError("Invalid scene identity")
        binding = secrets.token_urlsafe(24)
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO bindings VALUES (?, ?, ?, ?, ?)", (binding, self.owner, pid, token, epoch))
        return {"binding": binding, "pid": pid, "scene_name": scene["scene_name"], "scene_epoch": epoch}

    def _target(self, binding: str) -> sqlite3.Row:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM bindings WHERE owner=? AND binding=?", (self.owner, binding)).fetchone()
        if row is None:
            raise ValueError("Unknown scene binding")
        return row

    def _call(self, target: sqlite3.Row, action: str, **kwargs):
        return self.dispatch(target["pid"], {"action": action, "expected_epoch": target["epoch"],
                                             "expected_instance": target["instance"], **kwargs})

    def query(self, binding: str) -> dict:
        return self._call(self._target(binding), "query")

    def capture(self, binding: str):
        target = self._target(binding)
        return _read_capture(self._call(target, "capture"))

    def apply(self, binding: str, operation_id: str, edits: list[dict]) -> dict:
        if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", operation_id):
            raise ValueError("Expected a 1–128 character operation ID")
        target = self._target(binding)
        edits = [edit.model_dump(exclude_unset=True) for edit in box_edits_adapter.validate_python(edits)]
        payload = json.dumps(edits, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        receipt_id = uuid4().hex
        with _active_lock:
            _active_ids.add(receipt_id)
        try:
            return self._submit(target, operation_id, edits, digest, receipt_id)
        finally:
            with _active_lock:
                _active_ids.discard(receipt_id)

    def _submit(self, target, operation_id, edits, digest, receipt_id) -> dict:
        binding = target["binding"]
        with closing(self._connect()) as db, db:
            added = db.execute("""
                INSERT INTO operations (owner,operation_id,binding,digest,receipt_id,state)
                VALUES (?,?,?,?,?,'running') ON CONFLICT(owner,operation_id) DO NOTHING
            """, (self.owner, operation_id, binding, digest, receipt_id)).rowcount
            if not added:
                row = self._operation(db, binding, operation_id)
                if row["digest"] != digest:
                    raise ValueError("Operation ID was already used with different edits")
        if not added:
            return self.status(binding, operation_id)

        try:
            result = self._call(target, "apply", operations=edits, operation_id=receipt_id)
            state = "succeeded"
        except RejectedEdit as exc:
            state, result = "failed", {"message": str(exc)}
        except Exception as exc:
            # May have committed, even if the response is malformed. Never resend.
            state, result = "unknown", {"message": str(exc)}
        return self._finish(operation_id, state, result)

    def _operation(self, db: sqlite3.Connection, binding: str, operation_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM operations WHERE owner=? AND binding=? AND operation_id=?",
                         (self.owner, binding, operation_id)).fetchone()
        if row is None:
            raise ValueError("Unknown operation for this scene binding")
        return row

    def _finish(self, operation_id: str, state: str, result: dict) -> dict:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE operations SET state=?, result=? WHERE owner=? AND operation_id=?",
                       (state, json.dumps(result, allow_nan=False), self.owner, operation_id))
        return {"operation_id": operation_id, "state": state, "result": result}

    def status(self, binding: str, operation_id: str) -> dict:
        with closing(self._connect()) as db:
            row = self._operation(db, binding, operation_id)
        state = row["state"]
        with _active_lock:
            if state == "running" and row["receipt_id"] not in _active_ids:
                state = "unknown"
        if state == "unknown":
            try:
                receipt = self._call(self._target(binding), "receipt", operation_id=row["receipt_id"])
            except Exception:
                receipt = {}
            if receipt.get("found") and isinstance(receipt.get("result"), dict):
                return self._finish(operation_id, "succeeded", receipt["result"])
        return {"operation_id": operation_id, "state": state,
                "result": json.loads(row["result"]) if row["result"] else None}
