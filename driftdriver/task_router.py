# ABOUTME: Task routing layer — dispatches workgraph tasks to different executors based on tags.
# ABOUTME: Routes to HTTP agent endpoints, scheduled execution, or default wg daemon.

from __future__ import annotations

import json
import subprocess
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from driftdriver.acceptance_gate import check_task
from driftdriver.manual_owner import apply_manual_owner_policy
from driftdriver.policy import load_drift_policy
from driftdriver.speedriftd_state import load_dispatch_authority
from driftdriver.workgraph import (
    WorkgraphDirectoryConflictError,
    classify_publication_result,
    resolve_workgraph_dir,
)


@dataclass
class ExecutorConfig:
    """Configuration for a single task executor."""

    name: str
    type: str  # "http", "schedule", "claude", "pi", "wg-daemon"
    endpoint: str  # URL for http type
    tag_match: str  # pattern like "agent:samantha" or "schedule:*"


@dataclass
class RoutingConfig:
    """Top-level routing configuration read from drift-policy.toml."""

    enabled: bool
    default_executor: str
    executors: dict[str, ExecutorConfig]


@dataclass
class DispatchResult:
    """Outcome of dispatching a single task."""

    task_id: str
    dispatched: bool
    executor: str
    error: str | None = None
    skipped_reason: str | None = None


def load_routing_config(policy_path: Path) -> RoutingConfig:
    """Read [routing] section from drift-policy.toml.

    Returns defaults (enabled=False) if the file or section is missing.
    """
    if not policy_path.exists():
        return RoutingConfig(enabled=False, default_executor="wg-daemon", executors={})

    with open(policy_path, "rb") as f:
        data = tomllib.load(f)

    routing = data.get("routing")
    if routing is None:
        return RoutingConfig(enabled=False, default_executor="wg-daemon", executors={})

    enabled = bool(routing.get("enabled", False))
    default_executor = str(routing.get("default_executor", "wg-daemon"))

    executors: dict[str, ExecutorConfig] = {}
    raw_executors = routing.get("executors", {})
    for name, cfg in raw_executors.items():
        executors[name] = ExecutorConfig(
            name=name,
            type=str(cfg.get("type", "wg-daemon")),
            endpoint=str(cfg.get("endpoint", "")),
            tag_match=str(cfg.get("tag_match", "")),
        )

    return RoutingConfig(
        enabled=enabled,
        default_executor=default_executor,
        executors=executors,
    )


def _tag_matches(tag: str, pattern: str) -> bool:
    """Check if a tag matches a pattern.

    Exact match: "agent:samantha" matches "agent:samantha"
    Wildcard:    "schedule:*" matches any tag starting with "schedule:"
    """
    if pattern.endswith(":*"):
        prefix = pattern[:-1]  # "schedule:"
        return tag.startswith(prefix)
    return tag == pattern


def _task_owner(task: dict) -> str | None:
    """Return the durable task owner recorded in Workgraph, if any."""
    owner = task.get("agent")
    if not isinstance(owner, str):
        return None
    owner = owner.strip()
    return owner or None


def _match_executor_for_owner(
    owner: str, config: RoutingConfig
) -> ExecutorConfig | None:
    """Resolve an executor from a task owner using existing agent:* routing."""
    owner_tag = f"agent:{owner}"
    for executor in config.executors.values():
        if _tag_matches(owner_tag, executor.tag_match):
            return executor
    return None


def match_executor(task: dict, config: RoutingConfig) -> ExecutorConfig | None:
    """Match a task to an executor based on ownership first, then tags.

    Workgraph uses ``agent`` as the durable owner/designated assignee and
    ``assigned`` as the transient runtime claimer. If a task has an explicit
    owner, that owner is authoritative for routing; do not override it with a
    generic fallback executor.

    Returns the first matching executor, or None if no match.
    """
    owner = _task_owner(task)
    if owner is not None:
        return _match_executor_for_owner(owner, config)

    tags = task.get("tags", [])
    if not tags:
        return None

    for executor in config.executors.values():
        for tag in tags:
            if _tag_matches(tag, executor.tag_match):
                return executor

    return None


def _parse_schedule_tag(tag: str) -> datetime | None:
    """Parse a schedule tag into a datetime.

    Supports:
      - schedule:HH:MM          → today at that time (UTC)
      - schedule:YYYY-MM-DDTHH:MM → exact datetime (UTC)

    Returns None for non-schedule tags or unparseable values.
    """
    if not tag.startswith("schedule:"):
        return None

    value = tag[len("schedule:"):]

    # Try ISO datetime first: YYYY-MM-DDTHH:MM
    if "T" in value:
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            return None

    # Try time-only: HH:MM
    parts = value.split(":")
    if len(parts) == 2:
        try:
            hour = int(parts[0])
            minute = int(parts[1])
            now = datetime.now(timezone.utc)
            return now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except (ValueError, TypeError):
            return None

    return None


def _parse_task_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _not_before_allows_dispatch(task: dict[str, Any]) -> bool:
    not_before = _parse_task_datetime(task.get("not_before"))
    if not_before is None:
        return True
    return datetime.now(timezone.utc) >= not_before


def dispatch_task(
    task: dict, executor: ExecutorConfig, repo_path: Path
) -> DispatchResult:
    """Dispatch a task to the given executor.

    For type "http":     POST to endpoint with task payload.
    For type "claude":   Spawn claude subprocess via `wg spawn`.
    For type "pi":       Spawn pi subprocess via `wg spawn --executor pi`.
    For type "schedule": Check if time has arrived, dispatch if so.
    For type "wg-daemon": Return skip (let the daemon handle it).
    """
    task_id = str(task.get("id", "unknown"))

    if executor.type == "wg-daemon":
        return DispatchResult(
            task_id=task_id,
            dispatched=False,
            executor=executor.name,
            skipped_reason="wg-daemon handles this task",
        )

    if executor.type == "http":
        return _dispatch_http(task, executor, repo_path)

    if executor.type == "claude":
        return _dispatch_claude(task, executor, repo_path)

    if executor.type == "pi":
        return _dispatch_pi(task, executor, repo_path)

    if executor.type == "schedule":
        return _dispatch_schedule(task, executor, repo_path)

    return DispatchResult(
        task_id=task_id,
        dispatched=False,
        executor=executor.name,
        error=f"Unknown executor type: {executor.type}",
    )


def _infer_category(task: dict) -> str:
    """Infer task category from tags and title for paia agent TaskRequest."""
    tags = task.get("tags", [])
    title = str(task.get("title", "")).lower()
    for tag in tags:
        if tag.startswith("category:"):
            return tag.split(":", 1)[1]
    if any(w in title for w in ("research", "investigate", "analyze", "explore")):
        return "research"
    if any(w in title for w in ("schedule", "meeting", "calendar", "reminder")):
        return "scheduling"
    if any(w in title for w in ("build", "implement", "fix", "create", "add")):
        return "build"
    if any(w in title for w in ("deploy", "release", "ship")):
        return "ops"
    return "request"


def _infer_urgency(task: dict) -> str:
    """Infer urgency from tags."""
    tags = task.get("tags", [])
    for tag in tags:
        if tag in ("urgent", "urgency:immediate", "priority:high"):
            return "immediate"
    return "routine"


def _dispatch_http(
    task: dict, executor: ExecutorConfig, repo_path: Path
) -> DispatchResult:
    """POST task payload to an HTTP endpoint.

    Formats the payload to match paia agent TaskRequest schema:
    {task_id, source, category, urgency, context}.
    """
    task_id = str(task.get("id", "unknown"))

    # Build payload matching paia agent TaskRequest (Pydantic model)
    payload = json.dumps({
        "task_id": task_id,
        "source": "speedrift-router",
        "category": _infer_category(task),
        "urgency": _infer_urgency(task),
        "context": {
            "title": task.get("title", ""),
            "description": task.get("description", ""),
            "tags": task.get("tags", []),
            "repo": repo_path.name,
            "repo_path": str(repo_path),
            "wg_task_id": task_id,
        },
    }).encode("utf-8")

    req = Request(
        executor.endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urlopen(req) as resp:
            return DispatchResult(
                task_id=task_id,
                dispatched=True,
                executor=executor.name,
            )
    except (URLError, OSError) as exc:
        return DispatchResult(
            task_id=task_id,
            dispatched=False,
            executor=executor.name,
            error=str(exc),
        )


def _dispatch_wg_spawn(
    task: dict, executor: ExecutorConfig, repo_path: Path, wg_executor: str
) -> DispatchResult:
    """Spawn a full wg agent via `wg spawn --executor <wg_executor>`.

    Shared by the claude and pi routing types — both resolve to a `wg spawn` with
    proper context, lifecycle, and registration, without the coordinator LLM that
    hangs. Clears stale graph locks before spawning. The task model (when set) is
    forwarded so the executor runs with the PlanForge-assigned model.
    """
    task_id = str(task.get("id", "unknown"))
    admitted, reason = _dispatch_admission(repo_path)
    if not admitted:
        return DispatchResult(
            task_id=task_id,
            dispatched=False,
            executor=executor.name,
            skipped_reason=f"dispatch admission denied: {reason}",
        )
    wg_dir = resolve_workgraph_dir(repo_path).path

    # Clear stale graph lock (crashed processes leave empty lock files)
    lock_path = wg_dir / "graph.lock"
    if lock_path.exists():
        try:
            lock_path.unlink()
        except OSError:
            pass

    cmd = ["wg", "--dir", str(wg_dir), "spawn", task_id, "--executor", wg_executor]

    # Use task model if specified, otherwise let wg resolve
    model = task.get("model")
    if model:
        cmd.extend(["--model", model])

    try:
        result = subprocess.run(
            cmd,
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return DispatchResult(
                task_id=task_id,
                dispatched=True,
                executor=executor.name,
            )
        else:
            error = result.stderr.strip()[:200] or result.stdout.strip()[:200] or "spawn failed"
            return DispatchResult(
                task_id=task_id,
                dispatched=False,
                executor=executor.name,
                error=error,
            )
    except subprocess.TimeoutExpired:
        return DispatchResult(
            task_id=task_id,
            dispatched=False,
            executor=executor.name,
            error="wg spawn timed out (30s) — possible graph lock or daemon issue",
        )
    except (OSError, FileNotFoundError) as exc:
        return DispatchResult(
            task_id=task_id,
            dispatched=False,
            executor=executor.name,
            error=str(exc),
        )


def _dispatch_claude(
    task: dict, executor: ExecutorConfig, repo_path: Path
) -> DispatchResult:
    """Spawn the claude executor via `wg spawn --executor claude`."""
    return _dispatch_wg_spawn(task, executor, repo_path, "claude")


def _dispatch_pi(
    task: dict, executor: ExecutorConfig, repo_path: Path
) -> DispatchResult:
    """Spawn the pi executor via `wg spawn --executor pi`.

    Pi is the default runtime; this makes `type = "pi"` a first-class routing
    target so a repo can configure `[routing.executors.pi] type = "pi"`.
    """
    return _dispatch_wg_spawn(task, executor, repo_path, "pi")


def _dispatch_schedule(
    task: dict, executor: ExecutorConfig, repo_path: Path
) -> DispatchResult:
    """Check if a schedule tag's time has arrived; dispatch if so."""
    task_id = str(task.get("id", "unknown"))
    tags = task.get("tags", [])

    # Find the first schedule: tag
    schedule_dt = None
    for tag in tags:
        if tag.startswith("schedule:"):
            schedule_dt = _parse_schedule_tag(tag)
            break

    if schedule_dt is None:
        return DispatchResult(
            task_id=task_id,
            dispatched=False,
            executor=executor.name,
            skipped_reason="No parseable schedule tag found",
        )

    now = datetime.now(timezone.utc)
    if now >= schedule_dt:
        return DispatchResult(
            task_id=task_id,
            dispatched=True,
            executor=executor.name,
        )
    else:
        return DispatchResult(
            task_id=task_id,
            dispatched=False,
            executor=executor.name,
            skipped_reason=f"Schedule not yet arrived (scheduled: {schedule_dt.isoformat()})",
        )


def _find_ready_tasks(graph_lines: list[dict]) -> list[dict]:
    """Find tasks that are open with all dependencies met.

    A task is ready when:
    - kind == "task"
    - status == "open"
    - all tasks in its "after" list have status in ("done", "abandoned")
    - it's not paused
    """
    statuses = {
        n["id"]: n.get("status", "")
        for n in graph_lines
        if n.get("kind") == "task"
    }
    terminal = {"done", "abandoned"}
    ready = []
    for node in graph_lines:
        if node.get("kind") != "task" or node.get("status") != "open":
            continue
        if node.get("paused"):
            continue
        if not _not_before_allows_dispatch(node):
            continue
        deps = node.get("after", [])
        if all(statuses.get(d, "") in terminal for d in deps):
            ready.append(node)
    return ready


def _read_graph_lines(graph_path: Path) -> list[dict[str, Any]]:
    """Read all JSONL lines from a graph file."""
    if not graph_path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in graph_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def _run_wg(repo_path: Path, *args: str, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    """Run a wg CLI command against the repo's workgraph directory.

    Uses wg's flock-based concurrency instead of direct graph.jsonl writes.
    """
    wg_dir = resolve_workgraph_dir(repo_path).path
    cmd = ["wg", "--dir", str(wg_dir)] + list(args)
    return subprocess.run(
        cmd,
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def claim_task(task_id: str, repo_path: Path, *, actor: str = "driftdriver-router") -> bool:
    """Claim a task via ``wg claim`` (flock-safe).

    Returns True if claimed, False if already in-progress or not found, or when
    lease authority denies admission (fail closed — no claim without an active
    supervise/autonomous lease).
    """
    if not _dispatch_admission(repo_path)[0]:
        return False
    try:
        result = _run_wg(repo_path, "claim", task_id, "--actor", actor)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    # Snapshot at claim: pin the verify commands the acceptance gate
    # will judge this attempt against, before any contract edits.
    try:
        from driftdriver.acceptance_gate import snapshot_verify

        snapshot_verify(resolve_workgraph_dir(repo_path).path, task_id)
    except Exception:  # noqa: BLE001 - the pin must never wedge a claim
        pass
    return True


def _unclaim_task(task_id: str, repo_path: Path) -> None:
    """Revert a claimed task back to open via ``wg unclaim`` (flock-safe)."""
    _run_wg(repo_path, "unclaim", task_id)
    _run_wg(repo_path, "log", task_id, "Unclaimed by router: dispatch failed, returning to open")


def _dispatch_admission(repo_path: Path) -> tuple[bool, str]:
    """Lease-gate Workgraph dispatch effects; fail closed without an active lease."""
    try:
        authority = load_dispatch_authority(repo_path)
    except WorkgraphDirectoryConflictError:
        raise
    except Exception:
        return False, "control state unavailable"
    if authority.get("enabled"):
        return True, str(authority.get("reason") or "admitted")
    return False, str(authority.get("reason") or "dispatch not authorized")


def route_ready_tasks(
    repo_path: Path, config: RoutingConfig
) -> list[DispatchResult]:
    """Load graph, find ready tasks, match executors, claim and dispatch.

    Returns a list of DispatchResult for each ready task processed. Short-
    circuits to an empty list when lease authority denies dispatch, so the
    router never claims or spawns without an active supervise/autonomous lease.
    """
    admitted, reason = _dispatch_admission(repo_path)
    if not admitted:
        return []
    wg_dir = resolve_workgraph_dir(repo_path).path
    graph_path = wg_dir / "graph.jsonl"
    nodes = _read_graph_lines(graph_path)
    ready = _find_ready_tasks(nodes)
    policy = load_drift_policy(wg_dir)

    results: list[DispatchResult] = []
    for raw_task in ready:
        task = apply_manual_owner_policy(
            raw_task,
            repo_path,
            routing_config=config,
            policy=policy,
        )
        owner = _task_owner(raw_task)
        if task is None:
            results.append(DispatchResult(
                task_id=str(raw_task["id"]),
                dispatched=False,
                executor=owner or config.default_executor,
                skipped_reason=(
                    f"Task owner '{owner}' has no configured executor; "
                    "holding for manual work"
                ),
            ))
            continue

        owner = _task_owner(task)
        manual_owner_assist = str(task.get("manual_owner_policy") or "") == "assist"
        executor = match_executor(task, config)
        if executor is None:
            if owner is not None and not manual_owner_assist:
                results.append(DispatchResult(
                    task_id=str(task["id"]),
                    dispatched=False,
                    executor=owner,
                    skipped_reason=(
                        f"Task owner '{owner}' has no configured executor; "
                        "holding for manual work"
                    ),
                ))
                continue
            # Use default executor
            executor = ExecutorConfig(
                name=config.default_executor,
                type=config.default_executor,
                endpoint="",
                tag_match="",
            )

        # Claim before dispatch (HTTP executors only — wg spawn handles its own claiming)
        if executor.type == "http":
            claimed = claim_task(str(task["id"]), repo_path, actor=executor.name)
            if not claimed:
                results.append(DispatchResult(
                    task_id=str(task["id"]),
                    dispatched=False,
                    executor=executor.name,
                    error="Failed to claim task",
                ))
                continue

        result = dispatch_task(task, executor, repo_path)

        # Unclaim on failure so the task is retried next tick (HTTP only — wg spawn doesn't claim on failure)
        if not result.dispatched and result.error and executor.type == "http":
            _unclaim_task(str(task["id"]), repo_path)

        results.append(result)

    return results


@dataclass
class CompletionResult:
    """Outcome of checking a dispatched task's completion status."""

    task_id: str
    completed: bool
    summary: str | None = None
    error: str | None = None


def _task_tags(task: dict[str, Any]) -> set[str]:
    return {str(tag) for tag in task.get("tags", [])}


def _requires_delivery_evidence(task: dict[str, Any]) -> bool:
    tags = _task_tags(task)
    return bool(
        {"media", "medium:image", "medium:video", "delivery:scheduled"} & tags
        and {"media", "medium:image", "medium:video"} & tags
    )


def _has_delivery_evidence(data: dict[str, Any]) -> bool:
    artifacts = data.get("artifacts")
    if isinstance(artifacts, list) and artifacts:
        return True
    packet = data.get("handoff_packet")
    if not isinstance(packet, dict):
        return False
    for key in (
        "artifacts",
        "files_changed",
        "message_to_user",
        "delivery",
        "delivered",
        "completion_ref",
        "result_url",
        "asset_id",
        "asset_ids",
    ):
        value = packet.get(key)
        if value:
            return True
    return False


def _completion_failure_reason(task: dict[str, Any], data: dict[str, Any]) -> str | None:
    error = data.get("error")
    if error:
        return str(error)[:500]
    packet = data.get("handoff_packet")
    if isinstance(packet, dict):
        verification = packet.get("verification")
        if isinstance(verification, dict) and verification.get("error"):
            return str(verification["error"])[:500]
    if _requires_delivery_evidence(task) and not _has_delivery_evidence(data):
        return "Agent reported done for a media delivery task with missing delivery evidence"
    return None


# Named internal recovery path for the only ``--skip-verify`` use in this
# repository. Per the installed wg CLI (``wg done --help``), ``--skip-verify``
# skips the binary's own verify-command gate and is a human escape hatch
# (blocked when WG_AGENT_ID is set — the router's daemon context is the one
# context that can pass it). The router uses it solely to complete work that
# a remote HTTP executor already ran, after driftdriver's acceptance gate
# (``check_task``) has evaluated the task locally; the reason is recorded in
# the task log with every such completion.
_ROUTER_SKIP_VERIFY_REASON = (
    "router-internal completion path: the remote HTTP executor already ran "
    "the work, and driftdriver's acceptance gate (check_task) evaluated the "
    "task locally before this wg done; wg's own verify-command gate is "
    "skipped only for this named path"
)


def _skip_verify_args(reason: str | None) -> list[str]:
    """Authorize ``--skip-verify`` only with a non-empty internal reason.

    A blank reason can never authorize a verify-gate bypass: the guard fails
    closed instead of silently emitting (or dropping) the flag.
    """
    if reason is None:
        return []
    if not reason.strip():
        raise ValueError(
            "--skip-verify requires a non-empty internal reason; refusing to "
            "build a verify-gate bypass"
        )
    return ["--skip-verify"]


def check_agent_completions(
    repo_path: Path, config: RoutingConfig
) -> list[CompletionResult]:
    """Poll HTTP agent endpoints for in-progress tasks and mark completed ones as done.

    For each in-progress task with an agent tag:
    1. Match the tag to an HTTP executor
    2. GET the task status from the agent endpoint
    3. If status is "done", run the acceptance gate, then mark the wg task
       as done via ``wg done`` (flock-safe)
    4. If status is "failed", mark the wg task as failed via ``wg fail`` (flock-safe)
    """
    wg_dir = resolve_workgraph_dir(repo_path).path
    graph_path = wg_dir / "graph.jsonl"
    nodes = _read_graph_lines(graph_path)
    results: list[CompletionResult] = []

    for node in nodes:
        if node.get("kind") != "task" or node.get("status") != "in-progress":
            continue

        # Only check tasks with agent tags that match HTTP executors
        executor = match_executor(node, config)
        if executor is None or executor.type != "http":
            continue

        task_id = str(node.get("id", ""))
        check_url = executor.endpoint.rstrip("/")
        # Transform /api/agent/task → /api/agent/task/{task_id}
        status_url = f"{check_url}/{task_id}"

        try:
            req = Request(status_url, headers={"Accept": "application/json"})
            with urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            results.append(CompletionResult(
                task_id=task_id, completed=False,
                error=f"Status check failed: {str(exc)[:100]}",
            ))
            continue

        agent_status = str(data.get("status", "")).lower()
        summary = data.get("summary", "")

        if agent_status == "done":
            failure_reason = _completion_failure_reason(node, data)
            if failure_reason is not None:
                _run_wg(repo_path, "log", task_id,
                         f"Rejected agent done via router: {failure_reason}")
                _run_wg(repo_path, "fail", task_id, "--reason", failure_reason)
                results.append(CompletionResult(
                    task_id=task_id, completed=True, error=failure_reason,
                ))
                continue
            # Acceptance gate first: ordinary completion cannot silently
            # bypass verification. A blocking gate keeps the task in its
            # current status (same contract as ExecutorShim's COMPLETE_TASK).
            gate = check_task(wg_dir, task_id, record_degrade=True)
            if gate.is_blocking:
                _run_wg(repo_path, "log", task_id,
                        f"Router completion blocked by acceptance gate: {gate.reason}")
                results.append(CompletionResult(
                    task_id=task_id, completed=False,
                    error=f"acceptance gate blocked completion: {gate.reason}",
                ))
                continue
            _run_wg(repo_path, "log", task_id,
                    f"Completed by agent via router. Summary: {str(summary)[:200]} "
                    f"(--skip-verify reason: {_ROUTER_SKIP_VERIFY_REASON})")
            done_result = _run_wg(
                repo_path, "done", task_id,
                *_skip_verify_args(_ROUTER_SKIP_VERIFY_REASON),
            )
            outcome = classify_publication_result(done_result)
            if outcome.status != "published":
                # Publication (here: the completion state change) did not
                # apply — e.g. shared-root contention or a dependency the
                # binary refuses to complete. Record the wait and return a
                # structured retryable result instead of reporting success,
                # which would silently re-issue wg done on the next poll.
                _run_wg(repo_path, "log", task_id,
                        f"Completion publication waiting: {outcome.reason}")
                results.append(CompletionResult(
                    task_id=task_id, completed=False,
                    error=f"completion not published (coordination wait): "
                          f"{outcome.reason}",
                ))
                continue
            results.append(CompletionResult(
                task_id=task_id, completed=True, summary=str(summary)[:500],
            ))

        elif agent_status == "failed":
            failure_reason = str(data.get("error", "Agent reported failure"))[:500]
            _run_wg(repo_path, "log", task_id,
                     f"Failed by agent via router: {failure_reason}")
            _run_wg(repo_path, "fail", task_id, "--reason", failure_reason)
            results.append(CompletionResult(
                task_id=task_id, completed=True, error=failure_reason,
            ))

        # Status "accepted" or "running" → still in progress, skip

    return results


def route_ecosystem(
    workspace_root: Path,
    routing_config: RoutingConfig,
    repo_names: list[str] | None = None,
) -> dict:
    """Route ready tasks across multiple repos in the workspace.

    Returns a summary dict keyed by repo name.
    """
    if repo_names is None:
        repos: list[Path] = []
        for candidate in workspace_root.iterdir():
            if not candidate.is_dir():
                continue
            try:
                resolution = resolve_workgraph_dir(candidate)
            except FileNotFoundError:
                continue
            if resolution.initialized:
                repos.append(candidate)
        repo_names = [r.name for r in repos]

    summary: dict[str, Any] = {}
    for name in repo_names:
        repo_path = workspace_root / name
        try:
            wg_dir = resolve_workgraph_dir(repo_path).path
        except FileNotFoundError:
            summary[name] = {"skipped": True, "reason": "no workgraph"}
            continue

        if not (wg_dir / "graph.jsonl").exists():
            summary[name] = {"skipped": True, "reason": "no workgraph"}
            continue

        # Load per-repo config if available, else use provided
        per_repo_policy = wg_dir / "drift-policy.toml"
        if per_repo_policy.exists():
            repo_config = load_routing_config(per_repo_policy)
        else:
            repo_config = routing_config

        results = route_ready_tasks(repo_path, repo_config)
        dispatched = sum(1 for r in results if r.dispatched)
        skipped = sum(1 for r in results if not r.dispatched)
        errors = [r.error for r in results if r.error]

        summary[name] = {
            "dispatched": dispatched,
            "skipped": skipped,
            "errors": errors,
            "results": results,
        }

    return summary
