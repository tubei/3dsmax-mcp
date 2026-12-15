"""Validate the read-only tools against the native contract without a 3ds Max process."""

import ctypes
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from mcp.server.fastmcp.exceptions import ToolError


class ReadOnlyToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.object(ctypes, "WinDLL", getattr(ctypes, "WinDLL", MagicMock()), create=True):
            from maxmcp import server

        self.server = server
        self.client = server.client
        self.manager = server.mcp._tool_manager
        self.send = self.enterContext(patch.object(self.client, "send_command"))

    def test_package_version_without_either_manifest(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(self.server, "__file__", str(root / "maxmcp" / "server.py")), \
                patch("importlib.metadata.version", return_value="2.2.0") as version:
            self.assertEqual(self.server._package_version(), "2.2.0")
            version.assert_called_once_with("3dsmax-mcp")

    async def test_describe_class_schema_matches_native_kinds(self):
        handler = Path(__file__).resolve().parents[1] / "native/src/core/handlers/param_handlers.cpp"
        kind_table = handler.read_text(encoding="utf-8").split("const KindEntry kKinds[] = {", 1)[1].split("};", 1)[0]
        native_kinds = re.findall(r'\{"([a-z0-9_]+)",', kind_table)
        model = self.manager.get_tool("describe_class").fn_metadata.arg_model
        kind_schema = model.model_json_schema()["properties"]["kind"]
        variants = kind_schema.get("anyOf", [kind_schema])
        kinds = [value for schema in variants for value in schema.get("enum", [])]
        self.assertCountEqual(kinds, native_kinds)
        with self.assertRaisesRegex(ToolError, r"(?s)kind.*object"):
            await self.manager.call_tool("describe_class", {"class_name": "Helix", "kind": "object"})
        with self.assertRaisesRegex(ToolError, "kind"):
            await self.manager.call_tool("describe_class", {"class_name": "Helix", "kind": ""})
        self.send.assert_not_called()

    async def test_describe_class_sends_only_the_native_describe_action(self):
        reply = {"params": [{"name": "radius1"}]}
        self.send.return_value = {"result": json.dumps(reply)}
        with patch.object(type(self.client), "native_available", True):
            result = await self.manager.call_tool("describe_class", {
                "class_name": "Helix", "kind": "shape", "query": "radius", "offset": 3, "limit": 25,
                "expected_pid": 1101,
            })
        self.assertEqual(result, {"ok": True, "result": reply})
        self.assertEqual(self.send.call_args.kwargs, {"cmd_type": "native:parameters"})
        self.assertEqual(json.loads(self.send.call_args.args[0]), {
            "action": "describe", "class_name": "Helix", "kind": "shape", "query": "radius", "offset": 3, "limit": 25,
        })

    async def test_mx_help_stays_local(self):
        for arguments, expected in (
            ({}, "mx.tools by group"),
            ({"name": "query_scene"}, "query_scene("),
            ({"query": "boolean subtract", "limit": 1}, "boolean_operation("),
        ):
            with self.subTest(arguments=arguments):
                result = await self.manager.call_tool("mx_help", arguments)
                self.assertTrue(result["ok"])
                self.assertIn(expected, result["result"])
        unknown = await self.manager.call_tool("mx_help", {"name": "__missing_tool__"})
        self.assertEqual(unknown["error"]["code"], "NOT_FOUND")
        self.send.assert_not_called()

    async def test_query_scene_units_uses_one_read_only_probe(self):
        units = {"systemType": "Centimeters", "systemScale": 2.5, "displayType": "Metric",
                 "distanceBase": "system units"}
        self.send.return_value = {"result": json.dumps(units)}
        result = await self.manager.call_tool("query_scene", {"action": "units", "expected_pid": 1101})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"], units)
        self.send.assert_called_once()
        self.assertTrue(self.send.call_args.kwargs["probe"])
        for field in ("units.SystemType", "units.SystemScale", "units.DisplayType"):
            self.assertIn(field, self.send.call_args.args[0])

    async def test_query_scene_rejects_bad_arguments_before_sending(self):
        for args in (
            {"action": "class"},
            {"action": "class", "class_name": "Helix", "scope": "invalid"},
            {"action": "property"},
            {"action": "invalid"},
        ):
            with self.subTest(args=args):
                reply = await self.manager.call_tool("query_scene", args)
                self.assertEqual(reply["error"]["code"], "BAD_PARAM")
        self.send.assert_not_called()

    def test_script_read_only_classification_respects_arguments(self):
        from maxmcp.profiles import is_read_only

        for name, arguments, expected in (
            ("parameters", {}, True),
            ("parameters", {"action": "get"}, True),
            ("parameters", {"action": "set"}, False),
            ("cosmos_search", {}, True),
            ("cosmos_search", {"thumbnails": True}, False),
            ("get_tyflow_particle_count", {}, False),
            ("get_tyflow_particle_count", {"update": False}, True),
            ("get_tyflow_particles", {}, False),
            ("watch_scene", {"action": "get"}, True),
            ("watch_scene", {"action": "start"}, False),
            ("watch_scene", {"action": "clear"}, False),
            ("capture_viewport", {}, False),
            ("query_scene", {"action": "delta"}, True),
        ):
            with self.subTest(name=name, arguments=arguments):
                self.assertIs(is_read_only(name, arguments), expected)
