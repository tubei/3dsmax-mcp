import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import install


class InstallerClientTests(unittest.TestCase):
    def test_packaged_setup_passes_the_profile_and_clients(self):
        with (
            patch("sys.argv", ["installer", "--package-staged", "--skip-skill",
                               "--tool-profile", "full", "--clients", "codex,cursor"]),
            patch.object(install, "IS_PACKAGED", True),
            patch.object(install, "find_max_installations", return_value=[]),
            patch.object(install, "deploy_config") as deploy_config,
            patch.object(install, "set_ini_value"),
            patch.object(install, "fetch_max_packages"),
            patch.object(install, "install_skill"),
            patch.object(install, "register_agents") as register_agents,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(install.main(), 0)
        deploy_config.assert_called_once_with(tool_profile="full")
        register_agents.assert_called_once_with(frozenset({"codex", "cursor"}))

    def test_only_selected_clients_are_registered(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            cursor = home / ".cursor" / "mcp.json"
            cursor.parent.mkdir()
            cursor.write_text('{"mcpServers":{"existing":{"command":"old"}}}', encoding="utf-8")
            profiles = {"APPDATA": str(home / "Roaming"), "LOCALAPPDATA": str(home / "Local")}
            with (
                patch.dict(os.environ, profiles),
                patch.object(Path, "home", return_value=home),
                patch.object(install, "IS_PACKAGED", True),
                patch.object(install.shutil, "which", side_effect=lambda name: name) as which,
                patch.object(install, "run_agent_command", return_value=None) as command,
                patch.object(install, "register_opencode") as opencode,
                redirect_stdout(io.StringIO()),
            ):
                install.register_agents(frozenset({"codex", "cursor"}))

            which.assert_called_once_with("codex")
            command.assert_called_once()
            self.assertEqual(command.call_args.args[0][:4], ["codex", "mcp", "add", "3dsmax-mcp"])
            opencode.assert_not_called()
            servers = json.loads(cursor.read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual(servers["existing"], {"command": "old"})
            self.assertIn("3dsmax-mcp", servers)
            self.assertEqual(sorted(path.name for path in home.iterdir()), [".cursor"])

    def test_none_skips_client_detection_and_writes(self):
        with (
            patch("sys.argv", ["installer", "--clients", "none"]),
            patch.object(install.shutil, "which") as which,
            patch.object(install, "register_app_mcp_configs") as register_apps,
            redirect_stdout(io.StringIO()),
        ):
            install.register_agents(install.parse_args().clients)
        which.assert_not_called()
        register_apps.assert_not_called()

    def test_omitted_clients_preserve_automatic_registration(self):
        with patch("sys.argv", ["installer"]):
            self.assertIsNone(install.parse_args().clients)

    def test_unavailable_cli_is_skipped_with_a_manual_command(self):
        with (
            patch.object(install, "IS_PACKAGED", True),
            patch.object(install.shutil, "which", return_value=None) as which,
            patch.object(install, "run_agent_command") as command,
            redirect_stdout(io.StringIO()) as stdout,
        ):
            install.register_agents(frozenset({"claude_code"}))
        which.assert_called_once_with("claude")
        command.assert_not_called()
        self.assertIn("claude mcp add --scope user 3dsmax-mcp", stdout.getvalue())

    def test_invalid_client_selection_is_rejected(self):
        for value in ("none,codex", "unknown", "codex,", "claude-code", "claude-desktop"):
            with (
                self.subTest(value=value),
                patch("sys.argv", ["installer", "--clients", value]),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as failure:
                    install.parse_args()
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("invalid client selection", stderr.getvalue())

    def test_inno_task_names_are_accepted(self):
        script = (install.ROOT / "packaging/windows/setup.iss").read_text(encoding="utf-8")
        tasks = script.split("[Tasks]\n", 1)[1].split("\n[", 1)[0]
        names = re.findall(r'^Name: "([^"]+)"', tasks, flags=re.MULTILINE)
        with patch("sys.argv", ["installer", "--clients", ",".join(names)]):
            self.assertEqual(install.parse_args().clients, install.CLIENTS)
