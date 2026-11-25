import logging
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from maxmcp.cli import main
from maxmcp.web.config import DEFAULT_PORT, HOST, load_origins, load_port
from maxmcp.web.http import create_app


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


class WebHttpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.INFO)
        self.client = self.enterContext(TestClient(
            create_app((SITE, OTHER_SITE)),
            base_url=f"http://{HOST}:{DEFAULT_PORT}",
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

    def test_web_port_defaults_and_overrides(self):
        config = self.root / "user.ini"
        template = self.root / "template.ini"
        config.write_text(f"[web]\nallowed_origins = {SITE}\n", encoding="utf-8")
        self.assertEqual(load_port(config), 9765)
        self.assertEqual(load_port(config, template), 9765)
        template.write_text("[web]\nport = 9977\n", encoding="utf-8")
        self.assertEqual(load_port(config, template), 9977)
        for port in (1, 65535):
            config.write_text(f"[web]\nport = {port}\n", encoding="utf-8")
            self.assertEqual(load_port(config, template), port)
        for value in ("", "0", "65536", "-1", "abc"):
            with self.subTest(value=value):
                config.write_text(f"[web]\nport = {value}\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "port"):
                    load_port(config, template)

    def test_host_header_matches_the_listener_port(self):
        for port in (9765, 19876, 80):
            with self.subTest(port=port), TestClient(
                create_app((SITE,), port=port), base_url=f"http://{HOST}:{port}",
                headers={"Origin": SITE},
            ) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertEqual(client.get("/health", headers={"Host": f"{HOST}:{port}"}).status_code, 200)
                wrong_host = {"Host": f"{HOST}:12345"}
                self.assertEqual(client.get("/health", headers=wrong_host).status_code, 403)
                if port != 80:
                    self.assertEqual(client.get("/health", headers={"Host": HOST}).status_code, 403)

    def test_bad_origin_and_host_get_no_cors_grant(self):
        for origin in (None, "https://not.example", "null"):
            response = self.client.get("/health", headers={"Origin": origin} if origin else {})
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        response = self.client.get("/health", headers={"Origin": SITE, "Host": "evil.example"})
        self.assertEqual(response.status_code, 403)

    def test_health_discovery_and_removed_pairing(self):
        headers = {"Origin": SITE}
        health = self.client.get("/health", headers=headers)
        self.assertEqual(health.json(), {"service": "3dsmax-mcp", "transport": "streamable-http", "version": 2})
        self.assertEqual(health.headers["Access-Control-Allow-Origin"], SITE)
        self.assertEqual(self.client.post("/pair", headers=headers, json={"code": "123456"}).status_code, 404)

    def test_mcp_requires_initialization_and_accepts_session_headers(self):
        headers = {"Origin": SITE}
        self.assertEqual(self.client.post("/mcp", headers=headers).status_code, 400)
        preflight = self.client.options("/mcp", headers={
            **headers,
            "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "content-type,mcp-session-id,mcp-protocol-version",
        })
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual(preflight.headers["Access-Control-Allow-Origin"], SITE)

    def test_removed_scene_endpoint_returns_not_found(self):
        headers = {"Origin": SITE}
        requests = {
            "GET": {"headers": {**headers, "Accept": "application/json"}},
            "POST": {"headers": {**headers, "Accept": "application/json, text/event-stream"},
                     "json": {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}},
            "DELETE": {"headers": headers},
            "OPTIONS": {"headers": {"Origin": SITE, "Access-Control-Request-Method": "POST"}},
        }
        for method, kwargs in requests.items():
            with self.subTest(method=method):
                response = self.client.request(method, "/scene/mcp", **kwargs)
                self.assertEqual(response.status_code, 404, response.text)
