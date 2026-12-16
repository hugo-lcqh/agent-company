"""MCP server exposing the company tools with dispatcher/worker profile isolation."""

from __future__ import annotations

import argparse
import os
from typing import Any

from mcp.server.mcpserver import MCPServer

import tools

MCP_PROFILE_ENV = "CREW_MCP_PROFILE"
VALID_PROFILES = frozenset({"dispatcher", "worker"})


def resolve_profile(profile: str | None = None) -> str:
    """Resolve effective MCP profile (`dispatcher` or `worker`), forcing `worker` when CREW_WORKER=1."""
    if os.environ.get("CREW_WORKER") == "1":
        return "worker"
    if profile is not None:
        clean = str(profile).strip().lower()
        if clean not in VALID_PROFILES:
            raise ValueError(
                f"Invalid MCP profile {profile!r}; expected one of {sorted(VALID_PROFILES)}"
            )
        return clean
    env_profile = os.environ.get(MCP_PROFILE_ENV, "").strip().lower()
    if not env_profile:
        return "dispatcher"
    if env_profile not in VALID_PROFILES:
        raise ValueError(
            f"Invalid {MCP_PROFILE_ENV}={env_profile!r}; expected one of {sorted(VALID_PROFILES)}"
        )
    return env_profile


def check_memory_hygiene(
    content: str,
    scope: str = "general",
) -> dict[str, Any]:
    """Check text content for PII and secret violations before saving to durable memory."""
    return tools.check_memory_hygiene(
        content_or_path=content,
        scope=scope,
        is_file=False,
    )


def create_decision_gate(
    source: str,
    title: str,
    question: str,
    repo_or_channel: str = "",
    options: list[str] | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    artifact_ref: str | None = None,
) -> dict[str, Any]:
    """Create a pending Decision Gate in the server-configured SQLite Run Ledger."""
    return tools.create_decision_gate(
        source=source,
        title=title,
        question=question,
        repo_or_channel=repo_or_channel,
        options=options,
        run_id=run_id,
        task_id=task_id,
        artifact_ref=artifact_ref,
    )


def resolve_decision_gate(
    gate_id: str,
    decision: str,
    resolution: str = "",
    resolved_by: str = "owner",
) -> dict[str, Any]:
    """Resolve a pending Decision Gate (idempotent first-answer-wins)."""
    return tools.resolve_decision_gate(
        gate_id=gate_id,
        decision=decision,
        resolution=resolution,
        resolved_by=resolved_by,
    )


def list_needs_you(
    status: str = "pending",
    source: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List items in the unified Needs You decision gate queue across repos and MORETECH channels."""
    return tools.list_needs_you(
        status=status,
        source=source,
        limit=limit,
    )


def list_runs_status(
    repo_path: str | None = None,
    include_completed: bool = False,
    recent_hours: float = 24.0,
    limit: int = 20,
) -> dict[str, Any]:
    """List active and recently finished orchestration runs across repositories."""
    return tools.list_runs_status(
        repo_path=repo_path,
        include_completed=include_completed,
        recent_hours=recent_hours,
        limit=limit,
    )


def get_engine_health(
    window_hours: float = 24.0,
) -> dict[str, Any]:
    """Summarize engine/model reliability, latency, cooldowns, and effective chain readiness."""
    return tools.get_engine_health(
        window_hours=window_hours,
    )


def _worker_run_engineering_gate(
    test_command: str,
    worktree_path: str = ".",
    run_static_gates: bool = True,
    write_log_to_runs: bool = False,
) -> dict[str, Any]:
    """Execute unit tests, linter, security audit, and static gates (untrusted repo commands disabled)."""
    return tools.run_engineering_gate(
        test_command=test_command,
        worktree_path=worktree_path,
        run_static_gates=run_static_gates,
        write_log_to_runs=write_log_to_runs,
        allow_repo_gate_commands=False,
    )


_worker_run_engineering_gate.__name__ = "run_engineering_gate"


def _worker_list_task_worktrees(
    repo_path: str = ".",
) -> dict[str, Any]:
    """List task worktrees under `.orch-worktrees/*` for the target repository only."""
    return tools.list_task_worktrees(
        repo_path=repo_path,
        scan_roots=None,
        include_ledger_repos=False,
    )


_worker_list_task_worktrees.__name__ = "list_task_worktrees"


_WORKER_SAFE_MCP_TOOLS = (
    tools.verify_git_scope,
    _worker_run_engineering_gate,
    tools.run_marketing_gate,
    tools.validate_handoff_manifest,
    check_memory_hygiene,
    tools.quote_untrusted_text,
    _worker_list_task_worktrees,
)

_DISPATCHER_MCP_TOOLS = (
    tools.verify_git_scope,
    tools.run_engineering_gate,
    tools.run_marketing_gate,
    tools.validate_handoff_manifest,
    check_memory_hygiene,
    tools.quote_untrusted_text,
    tools.list_task_worktrees,
    tools.create_task_worktree,
    tools.cleanup_task_worktree,
    tools.reclaim_task_worktrees,
    tools.get_postiz_channels,
    tools.upload_postiz_asset,
    tools.publish_to_postiz,
    tools.list_postiz_posts,
    tools.edit_postiz_post,
    create_decision_gate,
    resolve_decision_gate,
    list_needs_you,
    list_runs_status,
    get_engine_health,
    tools.append_memory_note,
    tools.audit_secret_hygiene,
)


def build_server(profile: str = "dispatcher") -> MCPServer:
    """Build an MCPServer exposing tools allowed for `profile` (`dispatcher` or `worker`).

    Automatically forces `worker` profile when `CREW_WORKER=1` is set in the environment.
    """
    effective_profile = resolve_profile(profile)
    srv = MCPServer("company-tools")
    selected = _DISPATCHER_MCP_TOOLS if effective_profile == "dispatcher" else _WORKER_SAFE_MCP_TOOLS
    for tool_function in selected:
        srv.add_tool(tool_function)
    return srv


server = build_server(resolve_profile())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mcp_server.py")
    parser.add_argument(
        "--profile",
        choices=sorted(VALID_PROFILES),
        default=None,
        help=(
            "MCP tool exposure profile ('dispatcher' or 'worker'; "
            "defaults to CREW_MCP_PROFILE or 'dispatcher', forced to 'worker' when CREW_WORKER=1)."
        ),
    )
    ns = parser.parse_args(argv)
    srv = build_server(resolve_profile(ns.profile))
    srv.run()


if __name__ == "__main__":
    main()
