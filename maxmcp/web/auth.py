"""Per-user browser pairing and revocation shared by the HTTP service and Max UI."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path


CODE_TTL_SECONDS = 300
CODE_ATTEMPTS = 6
_CODE = re.compile(r"[0-9]{6}")
_TOKEN = re.compile(r"(?:v2\.)?[A-Za-z0-9_-]{43}")
_DEVICE = re.compile(r"[0-9a-f]{32}")
_NONCE = re.compile(r"[0-9a-f]{64}")


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


def _proof_key(token: str) -> bytes:
    return _digest(f"3dsmax-mcp:health-key:v1:{token}")


class PairingStore:
    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time):
        self.path = path
        self.clock = clock
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS desktop_code (
                    id INTEGER PRIMARY KEY CHECK(id = 1), digest BLOB NOT NULL,
                    deadline REAL NOT NULL, attempts INTEGER NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS devices (
                    digest BLOB PRIMARY KEY, origin TEXT NOT NULL,
                    device_id TEXT NOT NULL UNIQUE, proof_key BLOB NOT NULL
                )
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def issue_code(self) -> str:
        code = f"{secrets.randbelow(1_000_000):06d}"
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO desktop_code VALUES (1, ?, ?, ?)",
                (_digest(code), self.clock() + CODE_TTL_SECONDS, CODE_ATTEMPTS),
            )
        return code

    def redeem(self, origin: str, code: str) -> str | None:
        if not _CODE.fullmatch(code):
            return None
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            stored = db.execute("SELECT digest, deadline, attempts FROM desktop_code WHERE id = 1").fetchone()
            if stored is None or stored[1] <= self.clock() or stored[2] <= 0:
                return None
            if not hmac.compare_digest(stored[0], _digest(code)):
                db.execute("UPDATE desktop_code SET attempts = attempts - 1 WHERE id = 1")
                return None
            token = "v2." + secrets.token_urlsafe(32)
            db.execute("DELETE FROM desktop_code WHERE id = 1")
            db.execute(
                "INSERT INTO devices VALUES (?, ?, ?, ?)",
                (_digest(token), origin, secrets.token_hex(16), _proof_key(token)),
            )
            return token

    def authenticate(self, origin: str, token: str, desktop: bool = False) -> str | None:
        # Versioned tokens are hashed in full. Existing six-tool grants cannot
        # gain script access by altering their prefix or redeeming an old code.
        if not _TOKEN.fullmatch(token) or (desktop and not token.startswith("v2.")):
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT device_id FROM devices WHERE digest = ? AND origin = ?",
                (_digest(token), origin),
            ).fetchone()
        return row[0] if row else None

    def prove_identity(self, origin: str, device_id: str, nonce: str) -> str | None:
        if not (_DEVICE.fullmatch(device_id) and _NONCE.fullmatch(nonce)):
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT proof_key FROM devices WHERE device_id = ? AND origin = ?",
                (device_id, origin),
            ).fetchone()
        return hmac.new(row[0], bytes.fromhex(nonce), hashlib.sha256).hexdigest() if row else None

    def paired_devices(self) -> set[str]:
        """Owners whose already-open HTTP streams may continue receiving messages."""
        with self._connect() as db:
            return {row[0] for row in db.execute("SELECT device_id FROM devices")}

    def revoke_all(self) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM desktop_code")
            db.execute("DELETE FROM devices")
