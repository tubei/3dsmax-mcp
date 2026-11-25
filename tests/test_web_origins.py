import tempfile
import unittest
from pathlib import Path

from maxmcp.web.config import load_origins


class WebOriginTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / "mcp_config.ini"

    def read_origins(self, origins):
        self.config.write_text("[web]\nallowed_origins = " + origins, encoding="utf-8")
        return load_origins(config=self.config, template=self.config.with_suffix(".missing"))

    def test_mixed_https_and_http_loopback_origins(self):
        self.assertEqual(
            self.read_origins("https://flint-ai.cn:443, http://127.0.0.1:3002, "
                              "http://localhost:80, http://[::1]:3002, http://127.1.2.3:443"),
            ("https://flint-ai.cn", "http://127.0.0.1:3002", "http://localhost",
             "http://[::1]:3002", "http://127.1.2.3:443"),
        )

    def test_http_requires_an_exact_loopback_origin(self):
        for entry in (
            "http://example.com", "http://192.168.1.2:3002", "http://0.0.0.0",
            "http://[::]", "http://[::ffff:127.0.0.1]", "http://localhost.example.com",
            "http://127.0.0.1.example.com", "http://localhost@other.example",
            "http://127.0.0.1:3002/path", "http://localhost:*", "http://localhost:65536",
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.read_origins(entry)
