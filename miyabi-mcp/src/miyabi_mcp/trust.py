"""`miyabi-mcp trust`: after the user chooses to trust miyabi-mcp, let an agent use it without asking (DESIGN.md 10.2).

Runs on the agent's machine, once at install (and again after an upgrade adds tools). It approves every tool of
this server, and the notification daemon commands the tools tell the agent to run, in the agent's own config:

- Claude Code: `permissions.allow` in a settings file (user scope by default); the same entries leave `ask`.
- Codex: `default_tools_approval_mode = "approve"` on the server's table in config.toml, or per-tool
  `approval_mode` when the server is hosted inside pi-env-mcp (approving that whole server would also approve its
  bash), plus `rules/miyabi-mcp.rules` with prefix rules for the daemon commands.

Nothing is written unless the user confirms at the prompt or passes --yes; --print only shows the change.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tomllib
from pathlib import Path

from . import tools
from .config import LAUNCHER
from .util import MiyabiError, ok

DEFAULT_SERVER = "miyabi-pbs"
RULES_NAME = "miyabi-mcp.rules"


def _claude_server(name: str) -> str:
    """How Claude Code spells a server name inside tool names."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def hosted_prefix(server: str) -> str:
    """The prefix pi-env-mcp puts before a hosted server's tools (pi-env-mcp src/server.ts)."""
    return re.sub(r"[^A-Za-z0-9_]", "_", server) + "__"


def daemon_commands(launcher: str) -> list[list[str]]:
    """The argv prefixes of the commands notifications ask the agent to run (notify.py `_command`)."""
    return [[launcher, "notifyd"], [launcher, "notify", "listen"]]


# -- Claude Code ---------------------------------------------------------------------------------------------------

def claude_rules(server: str, via: str | None, launcher: str) -> list[str]:
    if via:
        prefix = f"mcp__{_claude_server(via)}__{hosted_prefix(server)}"
        mcp = [prefix + tool.name for tool in tools.TOOLS]
    else:
        mcp = [f"mcp__{_claude_server(server)}"]  # the whole server
    return mcp + [f"Bash({shlex.join(argv)}:*)" for argv in daemon_commands(launcher)]


def claude_settings_path(scope: str) -> Path:
    if scope == "user":
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    return Path.cwd() / ".claude" / ("settings.json" if scope == "project" else "settings.local.json")


def apply_claude(path: Path, rules: list[str], write: bool) -> dict:
    try:
        settings = json.loads(path.read_text()) if path.exists() else {}
    except json.JSONDecodeError as exc:
        raise MiyabiError("invalid_config", f"{path} is not JSON: {exc}") from None
    if not isinstance(settings, dict):
        raise MiyabiError("invalid_config", f"{path} does not hold a JSON object")
    permissions = settings.setdefault("permissions", {})
    allow = permissions.setdefault("allow", [])
    added = [rule for rule in rules if rule not in allow]
    allow.extend(added)
    asked = permissions.get("ask") or []
    unasked = [rule for rule in asked if rule in rules]  # ask wins over allow in Claude Code
    if unasked:
        permissions["ask"] = [rule for rule in asked if rule not in rules]
    if write and (added or unasked):
        _replace(path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    return {"file": str(path), "added": added, "removed_from_ask": unasked,
            "unchanged": [rule for rule in rules if rule not in added]}


# -- Codex ---------------------------------------------------------------------------------------------------------

def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_settings(server: str, via: str | None) -> list[tuple[tuple[str, ...], str, str]]:
    """(table path, key, value) entries for config.toml."""
    if via:
        prefix = hosted_prefix(server)
        return [(("mcp_servers", via, "tools", prefix + tool.name), "approval_mode", "approve") for tool in tools.TOOLS]
    return [(("mcp_servers", server), "default_tools_approval_mode", "approve")]


def codex_rules_text(launcher: str) -> str:
    lines = ["# Written by `miyabi-mcp trust`: the notification daemon commands that miyabi-mcp tools ask for."]
    lines += [f"prefix_rule(pattern={json.dumps(argv)}, decision=\"allow\")" for argv in daemon_commands(launcher)]
    return "\n".join(lines) + "\n"


def _key(part: str) -> str:
    return part if re.fullmatch(r"[A-Za-z0-9_-]+", part) else json.dumps(part)


def _header_path(line: str) -> tuple[str, ...] | None:
    """The table a `[a.b."c"]` line opens, or None for any other line (array tables included)."""
    text = line.strip()
    if not text.startswith("[") or text.startswith("[["):
        return None
    try:
        node = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    path = []
    while isinstance(node, dict) and len(node) == 1:
        (name, node), = node.items()
        path.append(name)
    return tuple(path)


def _line_key(line: str) -> str | None:
    try:
        parsed = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return None
    return next(iter(parsed)) if len(parsed) == 1 and not isinstance(next(iter(parsed.values())), dict) else None


def _get(doc: dict, path: tuple[str, ...]):
    for part in path:
        if not isinstance(doc, dict) or part not in doc:
            return None
        doc = doc[part]
    return doc


def edit_toml(text: str, entries: list[tuple[tuple[str, ...], str, str]]) -> tuple[str, list[str]]:
    """Set each key, keeping the rest of the file as it is; returns the new text and what changed."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    changed = []
    for path, key, value in entries:
        assignment = f"{key} = {json.dumps(value)}\n"
        headers = [i for i, line in enumerate(lines) if _header_path(line) == path]
        if not headers:
            lines += ["\n", "[" + ".".join(_key(p) for p in path) + "]\n", assignment]
            changed.append(".".join(path) + f".{key}")
            continue
        start = headers[0]
        end = next((i for i in range(start + 1, len(lines))
                    if _header_path(lines[i]) is not None or lines[i].lstrip().startswith("[[")), len(lines))
        current = next((i for i in range(start + 1, end) if _line_key(lines[i]) == key), None)
        if current is None:
            lines.insert(start + 1, assignment)
        elif lines[current] == assignment or tomllib.loads(lines[current]).get(key) == value:
            continue
        else:
            lines[current] = assignment
        changed.append(".".join(path) + f".{key}")
    return "".join(lines), changed


def apply_codex(home: Path, server: str, via: str | None, launcher: str, write: bool) -> dict:
    path = home / "config.toml"
    text = path.read_text() if path.exists() else ""
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise MiyabiError("invalid_config", f"{path} is not valid TOML: {exc}") from None
    registered = via or server
    if not isinstance(_get(before, ("mcp_servers", registered)), dict):
        raise MiyabiError("not_registered", f"{path} has no [mcp_servers.{registered}]: register the server with "
                          "Codex first (README: Register with an agent), or pass the name it has there")
    entries = codex_settings(server, via)
    new_text, changed = edit_toml(text, entries)
    try:
        after = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise MiyabiError("invalid_config", f"could not add the settings to {path} without breaking it ({exc}); "
                          f"set them by hand: {[('.'.join(p), k, v) for p, k, v in entries]}") from None
    wrong = [".".join(p) for p, k, v in entries if _get(after, (*p, k)) != v]
    if wrong:
        raise MiyabiError("invalid_config", f"could not set these in {path}; set them by hand: {wrong}")
    rules_path = home / "rules" / RULES_NAME
    rules = codex_rules_text(launcher)
    rules_changed = not rules_path.exists() or rules_path.read_text() != rules
    if write:
        if changed:
            _replace(path, new_text)
        if rules_changed:
            rules_path.parent.mkdir(parents=True, exist_ok=True)
            _replace(rules_path, rules)
    return {"file": str(path), "changed": changed, "rules_file": str(rules_path), "rules_changed": rules_changed}


# -- shared --------------------------------------------------------------------------------------------------------

def _replace(path: Path, text: str) -> None:
    """Write atomically, keeping the file's mode and one backup of the previous content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".miyabi-mcp.tmp")
    tmp.write_text(text)
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
        backup = path.with_name(path.name + ".miyabi-mcp.bak")
        backup.write_bytes(path.read_bytes())
    os.replace(tmp, path)


WARNING = """\
This lets {agent} use miyabi-mcp without asking you each time:
  - every miyabi-mcp tool ({count}), including job_submit (spends PBS budget within the project policy; each
    submission still goes through a checked dry-run plan) and job_cancel (only jobs this project submitted);
  - the notification daemon commands on this machine ({launcher} notifyd / notify listen).
Changes: {target}
Trust miyabi-mcp and approve all of this? [y/N] """


def confirm(agent: str, target: str, launcher: str) -> bool:
    if not sys.stdin.isatty():
        return False
    sys.stderr.write(WARNING.format(agent=agent, count=len(tools.TOOLS), launcher=launcher, target=target))
    sys.stderr.flush()
    return sys.stdin.readline().strip().lower() in {"y", "yes"}


def trust(agent: str, *, server: str = DEFAULT_SERVER, via: str | None = None, scope: str = "user",
          config_path: str | None = None, launcher: str | None = None, yes: bool = False,
          show_only: bool = False) -> dict:
    launcher = launcher or str(LAUNCHER)
    if agent == "claude":
        path = Path(config_path) if config_path else claude_settings_path(scope)
        rules = claude_rules(server, via, launcher)
        target = str(path)
    else:
        home = Path(config_path) if config_path else codex_home()
        target = f"{home / 'config.toml'} and {home / 'rules' / RULES_NAME}"
    write = not show_only
    if write and not yes and not confirm({"claude": "Claude Code", "codex": "Codex"}[agent], target, launcher):
        raise MiyabiError("not_confirmed", "nothing was changed: the user did not confirm. Run it in a terminal and "
                          "answer y, or pass --yes only after the user has chosen to trust miyabi-mcp")
    result = (apply_claude(path, rules, write) if agent == "claude"
              else apply_codex(home, server, via, launcher, write))
    if agent == "codex" and show_only:
        result["rules"] = codex_rules_text(launcher)
        result["settings"] = [{"table": ".".join(p), key: value} for p, key, value in codex_settings(server, via)]
    note = "restart the agent (or start a new session) to load the new permissions"
    return ok(agent=agent, written=write, server=server, via=via, launcher=launcher, **result,
              next=None if show_only else note)
