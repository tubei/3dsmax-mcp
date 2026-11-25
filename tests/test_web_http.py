import hashlib
import hmac
import logging
from contextlib import closing
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from maxmcp.cli import main
from maxmcp.web.auth import PairingStore
from maxmcp.web.config import auth_database, load_origins
from maxmcp.web.http import HOST, PORT, create_app
from maxmcp.web.schema import box_edits_adapter


SITE = "https://product.example"
OTHER_SITE = "https://test.example:8443"


class WebCliTests(unittest.TestCase):
    def test_explicit_http_mode_dispatches_without_importing_desktop_server(self):
        with patch.dict("sys.modules", {"maxmcp.server": None}), patch("maxmcp.web.http.main", return_value=0) as start:
            self.assertEqual(main(["--http"]), 0)
        start.assert_called_once_with(["serve"])

    def test_no_arguments_dispatches_to_existing_desktop_server(self):
        desktop = ModuleType("maxmcp.server")
        desktop.main = Mock(return_value=None)
        with patch.dict("sys.modules", {"maxmcp.server": desktop, "maxmcp.web.http": None}):
            self.assertIsNone(main([]))
        desktop.main.assert_called_once_with()

    def test_box_edit_constraints(self):
        create = {"op": "create_box", "name": "Box", "size_mm": [12, 9, 4], "position_mm": [0, 0, 0]}
        update = {"op": "update_box", "handle": 42, "position_mm": [0, -20, 1]}
        self.assertEqual(len(box_edits_adapter.validate_python([create, update])), 2)
        for edit in (
            {**create, "name": " "},
            {**create, "name": "盒" * 43},
            {**create, "name": "A\0B"},
            {**create, "size_mm": [True, 1, 1]},
            {**create, "size_mm": [float("inf"), 1, 1]},
            {**update, "handle": True},
            {**update, "position_mm": None},
            {"op": "update_box", "handle": 42},
        ):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                box_edits_adapter.validate_python([edit])


class WebHttpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = PairingStore(self.root / "auth.sqlite3")
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.INFO)
        self.client = self.enterContext(TestClient(
            create_app((SITE, OTHER_SITE), self.store, _TestOperations),
            base_url=f"http://{HOST}:{PORT}",
        ))

    def test_missing_and_explicitly_empty_configuration(self):
        user_config = self.root / "mcp_config.ini"
        template = self.root / "template.ini"
        template.write_text(f"[web]\nallowed_origins = {SITE}\n", encoding="utf-8")
        self.assertEqual(load_origins(user_config, template), (SITE,))
        user_config.write_text("[web]\nallowed_origins =\n", encoding="utf-8")
        self.assertEqual(load_origins(user_config, template), ())
        user_config.write_text(f"[web]\nallowed_origins = {SITE}, {OTHER_SITE}\n", encoding="utf-8")
        self.assertEqual(load_origins(user_config, template), (SITE, OTHER_SITE))
        user_config.write_text("[web]\nallowed_origins = https://*.example\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_origins(user_config, template)

    def test_pairing_database_is_scoped_to_the_current_installation(self):
        install_id = "00" * 16
        with patch("maxmcp.web.config.runtime_directory", return_value=self.root):
            with patch("maxmcp.web.config._installation_id", return_value=install_id):
                self.assertEqual(auth_database(), self.root / f"auth-{install_id}.sqlite3")
            with patch("maxmcp.web.config._installation_id", return_value=None):
                self.assertEqual(auth_database(), self.root / "auth.sqlite3")

    def test_bad_origin_and_host_get_no_cors_grant(self):
        for origin in (None, "https://not.example", "null"):
            response = self.client.get("/health", headers={"Origin": origin} if origin else {})
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        response = self.client.get("/health", headers={"Origin": SITE, "Host": "evil.example"})
        self.assertEqual(response.status_code, 403)

    def test_pairing_is_single_use_origin_bound_and_revocable(self):
        code = self.store.issue_code()
        origin = {"Origin": SITE}
        paired = self.client.post("/pair", json={"code": code}, headers=origin)
        self.assertEqual(paired.status_code, 200, paired.text)
        self.assertEqual(self.store.paired_devices(), {paired.json()["device_id"]})
        self.assertEqual(self.client.post("/pair", json={"code": code}, headers=origin).status_code, 401)
        token = paired.json()["token"]
        self.assertIsNotNone(PairingStore(self.root / "auth.sqlite3").authenticate(SITE, token))
        wrong_origin = self.client.post("/mcp", headers={"Origin": OTHER_SITE, "Authorization": "Bearer " + token})
        self.assertEqual(wrong_origin.status_code, 401)
        self.store.revoke_all()
        self.assertEqual(self.store.paired_devices(), set())
        revoked = self.client.post("/mcp", headers={**origin, "Authorization": "Bearer " + token})
        self.assertEqual(revoked.status_code, 401)

    def test_expired_and_exhausted_codes(self):
        now = [0.0]
        store = PairingStore(self.root / "clocked.sqlite3", clock=lambda: now[0])
        code = store.issue_code()
        now[0] = 301
        self.assertIsNone(store.redeem(SITE, code))
        code = store.issue_code()
        wrong_code = "111111" if code != "111111" else "222222"
        for attempt in range(6):
            self.assertIsNone(store.redeem(SITE, wrong_code), attempt)
        self.assertIsNone(store.redeem(SITE, code))

    def test_only_one_request_can_redeem_a_code(self):
        code = self.store.issue_code()
        with ThreadPoolExecutor(max_workers=2) as executor:
            tokens = list(executor.map(self.store.redeem, (SITE, OTHER_SITE), (code, code)))
        self.assertEqual(sum(token is not None for token in tokens), 1)

    def test_health_challenge_proves_knowledge_of_the_paired_credential(self):
        code = self.store.issue_code()
        paired = self.client.post("/pair", json={"code": code}, headers={"Origin": SITE}).json()
        nonce = "ab" * 32
        query = {"device_id": paired["device_id"], "nonce": nonce}
        proof = self.client.get("/health", params=query, headers={"Origin": SITE})
        key = hashlib.sha256(f"3dsmax-mcp:health-key:v1:{paired['token']}".encode("ascii")).digest()
        expected = hmac.new(key, bytes.fromhex(nonce), hashlib.sha256).hexdigest()
        self.assertEqual(proof.json()["proof"], expected)
        self.assertNotIn(paired["token"], proof.text)
        self.assertEqual(self.client.get("/health", params=query, headers={"Origin": OTHER_SITE}).status_code, 401)
        self.store.revoke_all()
        self.assertEqual(self.client.get("/health", params=query, headers={"Origin": SITE}).status_code, 401)

    def test_legacy_credentials_keep_their_original_permissions(self):
        token = "a" * 43
        # Recreate the grants and outstanding code of the previous six-tool release.
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("INSERT INTO devices VALUES (?, ?, ?, ?)",
                       (hashlib.sha256(token.encode()).digest(), SITE, "old-device", b"proof-key"))
            db.execute("CREATE TABLE IF NOT EXISTS code (id INTEGER PRIMARY KEY, digest BLOB, deadline REAL, attempts INTEGER)")
            db.execute("INSERT OR REPLACE INTO code VALUES (1, ?, 9999999999, 6)",
                       (hashlib.sha256(b"987654").digest(),))
        headers = {"Origin": SITE, "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
        reopen = PairingStore(self.store.path)
        self.assertIsNone(reopen.redeem(SITE, "987654"))
        standard = self.client.post("/mcp", headers=headers)
        self.assertEqual(standard.status_code, 401, standard.text)
        scene = self.client.post("/scene/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(scene.status_code, 200, scene.text)
        self.assertIn("apply_scene_edits", {t["name"] for t in scene.json()["result"]["tools"]})

    def test_both_endpoints_require_pairing_and_accept_session_headers(self):
        for endpoint in ("/mcp", "/scene/mcp"):
            headers = {"Origin": SITE}
            self.assertEqual(self.client.post(endpoint, headers=headers).status_code, 401)
            preflight = self.client.options(endpoint, headers={**headers,
                "Access-Control-Request-Method": "DELETE",
                "Access-Control-Request-Headers": "authorization,mcp-session-id,mcp-protocol-version"})
            self.assertEqual(preflight.status_code, 200, preflight.text)

    def test_scene_endpoint_keeps_the_scoped_tools(self):
        preflight = self.client.options("/scene/mcp", headers={
            "Origin": SITE,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type, mcp-protocol-version",
        })
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual(preflight.headers["Access-Control-Allow-Origin"], SITE)
        token = self.store.redeem(SITE, self.store.issue_code())
        headers = {
            "Origin": SITE,
            "Authorization": "Bearer " + token,
            "Accept": "application/json, text/event-stream",
        }
        initialized = self.client.post("/scene/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        })
        self.assertEqual(initialized.status_code, 200, initialized.text)
        response = self.client.post("/scene/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/list",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({item["name"] for item in response.json()["result"]["tools"]}, {
            "list_max_instances", "bind_scene", "query_scene", "capture_viewport",
            "apply_scene_edits", "get_operation_status",
        })
        edit_schema = next(item["inputSchema"] for item in response.json()["result"]["tools"]
                           if item["name"] == "apply_scene_edits")
        self.assertEqual(
            set(edit_schema["properties"]["edits"]["items"]["discriminator"]["mapping"]),
            {"create_box", "update_box"},
        )
        bound = self.client.post("/scene/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "bind_scene", "arguments": {"pid": 123}},
        })
        self.assertEqual(bound.status_code, 200, bound.text)
        self.assertEqual(bound.json()["result"]["structuredContent"], {
            "binding": f"{self.store.authenticate(SITE, token)}:123",
        })


class _TestOperations:
    def __init__(self, device_id):
        self.device_id = device_id

    def bind(self, pid):
        return {"binding": f"{self.device_id}:{pid}"}
