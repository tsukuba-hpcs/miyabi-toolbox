"""The MCP stdio server, built on the official SDK's low-level Server (DESIGN.md 6.1).

Tool work is synchronous (PBS commands, files) and runs in worker threads, so one slow call (job_wait)
never blocks the others. Results carry structuredContent and the same JSON as compact text.
"""

from __future__ import annotations

import threading
from dataclasses import replace

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import tools, version
from .config import Settings
from .project import receiver
from .storage import migrate
from .util import Lock, MiyabiError, check_notifier, compact, failure

# At most 2000 characters: pi-env-mcp, which can host this server on the login node, shows no more of a hosted server's
# instructions (DESIGN.md 5.4). Details live in the tool descriptions and in each result's `next`.
INSTRUCTIONS = """\
miyabi-mcp operates Miyabi PBS for this project: queries, submission, cancellation, a job ledger in
<project>/.miyabi-mcp/ and wake-ups. Rules:
- Call pbs_context first. The server runs on a login node and never runs workloads: tests, training
  and anything heavy run inside PBS jobs.
- Submitting is two calls: job_submit (dry run) shows the checked plan; show it to the user when the
  job is not clearly within their authorization, then call again with dry_run=false and the plan_digest.
  Size walltime from measurements (about 1.5x); a user's limit is a cap, never the request.
- FINISH and Exit_status=0 do not mean the application succeeded: check the outputs. A FINISH without
  a start time never ran.
- Do not poll in a loop. For jobs of a few minutes use job_wait. For longer ones submit with
  notify={"name": ..., "expected": <jobs in the group>, "message": <what to do next>}. After every
  registration or join, run the command the result's `next` names on your own machine, even when the
  daemon seems to run. With deliver=listener (the default) only daemon.listen_command shows the message
  (Claude Code: Bash with run_in_background=true); daemon.start_command alone never does. One receiver
  per notification: for two agents, two notifications. Meanwhile do work that does not need the jobs;
  with none left, end your turn and let the message wake you.
  When notified, read the jobs with job_get, then notify_ack with the token of the final message.
- Cancel only jobs this project submitted (job_cancel dry run first).
- Interactive work: interactive_plan only prepares a checked plan; follow its description and `next`.
  Run its launch_command in a pi-env-mcp terminal on the login node, then allocation_check_command IN
  THAT TERMINAL, and require ok=true before any work. A terminal timeout does not cancel the job.
"""


def build(settings: Settings) -> Server:
    # version.label() pins the commit this server runs (a long-lived server keeps it while the checkout moves on).
    server: Server = Server("miyabi-mcp", version=version.label(), instructions=INSTRUCTIONS)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [types.Tool(name=tool.name, title=tool.title, description=tool.description,
                           inputSchema=tool.input_schema, outputSchema=tools.OUTPUT_SCHEMA,
                           annotations=types.ToolAnnotations(title=tool.title, readOnlyHint=tool.read_only,
                                                             destructiveHint=tool.destructive,
                                                             idempotentHint=tool.idempotent, openWorldHint=True))
                for tool in tools.TOOLS]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        context = server.request_context
        token = context.meta.progressToken if context.meta else None
        session = context.session
        stop = threading.Event()
        hooks = {}
        if name == "job_wait":
            def progress(elapsed: float, total: float) -> None:
                if token is not None:
                    anyio.from_thread.run(session.send_progress_notification, token, elapsed, total,
                                          "waiting for jobs")
            hooks = {"cancelled": stop.is_set, "progress": progress}
        actor = {"client": getattr(getattr(session, "client_params", None), "clientInfo", None)}
        if name == "job_submit" and actor["client"] is not None:
            arguments = {**(arguments or {}), "_actor": {"client": f"{actor['client'].name} {actor['client'].version}"}}
        try:
            local = settings
            if settings.project_service:
                meta = context.meta.model_extra if context.meta else None
                metadata = (meta or {}).get("miyabi/session")
                if (name == "pbs_context" and isinstance(metadata, dict) and type(metadata.get("version")) is int
                        and metadata["version"] == 1 and metadata.get("role") == "notifier"):
                    check_notifier(metadata.get("notifier_id"))
                else:
                    identity = receiver(metadata)
                    local = replace(settings, receiver=identity)
                    if name == "job_submit":
                        arguments = {**(arguments or {}), "_actor": {"receiver_id": identity.receiver_id,
                                                                      "notifier_id": identity.notifier_id}}
            result = await anyio.to_thread.run_sync(lambda: tools.run(name, local, arguments, **hooks),
                                                    abandon_on_cancel=not settings.project_service or name == "job_wait")
        except MiyabiError as exc:
            result = failure(exc)
        except anyio.get_cancelled_exc_class():
            stop.set()
            raise
        note = version.stale_note()
        if note:
            result = {**result, "server_note": note}
        return types.CallToolResult(content=[types.TextContent(type="text", text=compact(result))],
                                    structuredContent=result, isError=not result.get("ok", False))

    return server


async def _main(settings: Settings) -> None:
    server = build(settings)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def serve(settings: Settings) -> int:
    if settings.project_service:
        state = settings.require_project()
        with Lock(state / "locks" / "project-service", timeout=0):
            migrate(state, empty_only=True)
            anyio.run(_main, settings)
    else:
        anyio.run(_main, settings)
    return 0
