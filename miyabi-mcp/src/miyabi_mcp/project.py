"""The project service's trusted stdio metadata and workstation command prefix."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .deliver import validate_shape
from .util import MiyabiError, check_notifier


@dataclass(frozen=True)
class Receiver:
    receiver_id: str
    notifier_id: str
    deliver: dict


def transport_prefix(text: str | None) -> tuple[str, ...]:
    if not text:
        return ()
    try:
        command = json.loads(text)
    except ValueError as exc:
        raise MiyabiError("project_transport", "MIYABI_PROJECT_EXEC_JSON must be a JSON argv array") from exc
    if (not isinstance(command, list) or not command or
            any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in command)):
        raise MiyabiError("project_transport", "project-exec prefix must contain nonempty strings")
    return tuple(command)


def delivery_target(value: dict | None) -> dict:
    if value is not None and not isinstance(value, dict):
        raise MiyabiError("invalid_arguments", "deliver must be an object")
    target = validate_shape(value)
    if target["method"] == "listener":
        return {"method": "listener"}
    if target["method"] == "pi":
        return {"method": "pi", "session": target["session"]}
    if target["method"] == "codex_queue":
        if not all(isinstance(target[key], str) for key in ("thread", "remote")):
            raise MiyabiError("invalid_arguments", "codex_queue requires a thread and Unix app-server address")
        return {key: target[key] for key in ("method", "thread", "remote")}
    raise MiyabiError("invalid_arguments", "project notifications use listener, pi or codex_queue")


def receiver(meta: dict | None) -> Receiver:
    if not isinstance(meta, dict) or type(meta.get("version")) is not int or meta["version"] != 1 \
            or meta.get("role") != "agent":
        raise MiyabiError("project_session_required", "project tools require trusted miyabi/session v1 agent metadata")
    return Receiver(check_notifier(meta.get("receiver_id")), check_notifier(meta.get("notifier_id")),
                    delivery_target(meta.get("deliver")))


def check_project(project_dir: Path | None, requested: Path | None) -> None:
    if project_dir is None or requested is None or project_dir.resolve() != requested.resolve():
        raise MiyabiError("project_mismatch", "the request is outside this project's service")
