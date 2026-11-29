"""`miyabi-mcp trust`: approving every tool in an agent's config, only after the user chose to."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from miyabi_mcp import cli, tools, trust  # noqa: E402
from miyabi_mcp.util import MiyabiError  # noqa: E402

LAUNCHER = "/opt/clone/miyabi-mcp/bin/miyabi-mcp"
CODEX_SERVER = '[mcp_servers.miyabi-g]\ncommand = "pi-env-mcp"\nargs = ["serve", "--host", "miyabi-g"]\n'


class TrustTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def cli(self, *argv: str) -> tuple[int, dict]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["trust", *argv, "--launcher", LAUNCHER])
        return code, json.loads(out.getvalue())

    def test_claude_hosted_allows_every_tool_and_the_daemon_commands(self):
        settings = self.dir / "settings.json"
        settings.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"],
                                                        "ask": ["mcp__miyabi-g__miyabi_pbs__job_submit", "Bash(rm:*)"]},
                                        "model": "opus"}))
        code, result = self.cli("--agent", "claude", "--via", "miyabi-g", "--config", str(settings), "--yes")
        self.assertEqual(code, 0, result)
        saved = json.loads(settings.read_text())
        allow = saved["permissions"]["allow"]
        for tool in tools.TOOLS:
            self.assertIn(f"mcp__miyabi-g__miyabi_pbs__{tool.name}", allow)
        self.assertIn(f"Bash({LAUNCHER} notifyd:*)", allow)
        self.assertIn(f"Bash({LAUNCHER} notify listen:*)", allow)
        self.assertEqual(allow[0], "Bash(ls:*)")
        self.assertEqual(saved["permissions"]["ask"], ["Bash(rm:*)"])  # ask would win over allow
        self.assertEqual(saved["model"], "opus")
        self.assertTrue((self.dir / "settings.json.miyabi-mcp.bak").exists())
        # A second run changes nothing.
        code, again = self.cli("--agent", "claude", "--via", "miyabi-g", "--config", str(settings), "--yes")
        self.assertEqual((code, again["added"], again["removed_from_ask"]), (0, [], []))

    def test_claude_direct_allows_the_whole_server(self):
        rules = trust.claude_rules("miyabi-pbs", None, LAUNCHER)
        self.assertEqual(rules[0], "mcp__miyabi-pbs")
        self.assertEqual(len(rules), 3)
        # pi-env-mcp turns any other character into "_" in the prefix it adds.
        self.assertTrue(trust.claude_rules("miyabi.pbs", "miyabi-g", LAUNCHER)[0].startswith("mcp__miyabi-g__miyabi_pbs__"))

    def test_nothing_is_written_without_the_users_choice(self):
        settings = self.dir / "settings.json"
        with mock.patch("sys.stdin", io.StringIO("")):  # not a terminal
            code, result = self.cli("--agent", "claude", "--config", str(settings))
        self.assertEqual((code, result["error"]["type"]), (1, "not_confirmed"))
        self.assertFalse(settings.exists())
        terminal = mock.Mock(isatty=lambda: True, readline=lambda: "n\n")
        with mock.patch("sys.stdin", terminal), mock.patch("sys.stderr", io.StringIO()) as prompt:
            code, result = self.cli("--agent", "claude", "--config", str(settings))
        self.assertEqual(result["error"]["type"], "not_confirmed")
        self.assertIn("job_submit", prompt.getvalue())
        self.assertFalse(settings.exists())
        terminal = mock.Mock(isatty=lambda: True, readline=lambda: "y\n")
        with mock.patch("sys.stdin", terminal), mock.patch("sys.stderr", io.StringIO()):
            code, result = self.cli("--agent", "claude", "--config", str(settings))
        self.assertEqual(code, 0, result)
        self.assertIn("mcp__miyabi-pbs", json.loads(settings.read_text())["permissions"]["allow"])

    def test_print_shows_without_writing(self):
        (self.dir / "config.toml").write_text(CODEX_SERVER)
        code, result = self.cli("--agent", "codex", "--via", "miyabi-g", "--config", str(self.dir), "--print")
        self.assertEqual(code, 0, result)
        self.assertFalse(result["written"])
        self.assertEqual(len(result["changed"]), len(tools.TOOLS))
        self.assertIn("prefix_rule", result["rules"])
        self.assertEqual((self.dir / "config.toml").read_text(), CODEX_SERVER)
        self.assertFalse((self.dir / "rules").exists())

    def test_codex_hosted_sets_each_tool_and_keeps_the_rest(self):
        config = self.dir / "config.toml"
        config.write_text(CODEX_SERVER + '\n[mcp_servers.miyabi-g.tools."miyabi_pbs__job_submit"]\n'
                          'approval_mode = "prompt"  # was asked\n\n[mcp_servers.miyabi-g.env]\nA = "1"\n\n'
                          '[profiles.x]\nmodel = "m"\n')
        code, result = self.cli("--agent", "codex", "--via", "miyabi-g", "--config", str(self.dir), "--yes")
        self.assertEqual(code, 0, result)
        saved = tomllib.loads(config.read_text())
        server = saved["mcp_servers"]["miyabi-g"]
        self.assertEqual({server["tools"][f"miyabi_pbs__{t.name}"]["approval_mode"] for t in tools.TOOLS}, {"approve"})
        self.assertNotIn("default_tools_approval_mode", server)  # that would approve pi-env-mcp's bash too
        self.assertEqual((server["env"], saved["profiles"]), ({"A": "1"}, {"x": {"model": "m"}}))
        rules = (self.dir / "rules" / "miyabi-mcp.rules").read_text()
        self.assertIn(f'prefix_rule(pattern=["{LAUNCHER}", "notifyd"], decision="allow")', rules)
        self.assertIn(f'prefix_rule(pattern=["{LAUNCHER}", "notify", "listen"], decision="allow")', rules)
        text = config.read_text()
        code, again = self.cli("--agent", "codex", "--via", "miyabi-g", "--config", str(self.dir), "--yes")
        self.assertEqual((code, again["changed"], again["rules_changed"]), (0, [], False))
        self.assertEqual(config.read_text(), text)

    def test_codex_direct_approves_the_server(self):
        config = self.dir / "config.toml"
        config.write_text('model = "x"\n\n[mcp_servers.miyabi_mcp]\ncommand = "/w/bin/miyabi-mcp"\n'
                          'default_tools_approval_mode = "prompt"\n\n[mcp_servers.other]\ncommand = "o"\n')
        code, result = self.cli("--agent", "codex", "--server", "miyabi_mcp", "--config", str(self.dir), "--yes")
        self.assertEqual(code, 0, result)
        saved = tomllib.loads(config.read_text())
        self.assertEqual(saved["mcp_servers"]["miyabi_mcp"],
                         {"command": "/w/bin/miyabi-mcp", "default_tools_approval_mode": "approve"})
        self.assertEqual(saved["mcp_servers"]["other"], {"command": "o"})

    def test_codex_needs_the_server_registered_first(self):
        (self.dir / "config.toml").write_text('model = "x"\n')
        code, result = self.cli("--agent", "codex", "--via", "miyabi-g", "--config", str(self.dir), "--yes")
        self.assertEqual((code, result["error"]["type"]), (1, "not_registered"))
        self.assertEqual((self.dir / "config.toml").read_text(), 'model = "x"\n')

    def test_codex_refuses_an_edit_that_would_break_the_file(self):
        # The tool tables already exist as dotted keys: a [table] header for them would be a redefinition.
        text = CODEX_SERVER + 'tools.miyabi_pbs__job_get.approval_mode = "prompt"\n'
        (self.dir / "config.toml").write_text(text)
        with self.assertRaises(MiyabiError) as caught:
            trust.apply_codex(self.dir, "miyabi-pbs", "miyabi-g", LAUNCHER, write=True)
        self.assertEqual(caught.exception.kind, "invalid_config")
        self.assertEqual((self.dir / "config.toml").read_text(), text)


if __name__ == "__main__":
    unittest.main()
