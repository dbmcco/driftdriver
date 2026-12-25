# ABOUTME: Check subcommand logic for driftdriver CLI.
# ABOUTME: Lane routing, findings collection, enforcement, and cmd_check/cmd_updates.

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from driftdriver.health import (
    blockers_done,
    compute_scoreboard,
    detect_cycle_from,
    find_duplicate_open_drift_groups,
    has_contract,
    is_active,
    is_drift_task,
    normalize_drift_key,
    rank_ready_drift_queue,
    redrift_depth,
)
from driftdriver.policy import load_drift_policy
from driftdriver.policy_enforcement import SEVERITY_RANK, collect_enforcement_findings, evaluate_enforcement
from driftdriver.routing_models import rule_based_routing
from driftdriver.smart_routing import gather_evidence
from driftdriver.speedrift_auto_update import auto_update_for_repo_changes
from driftdriver.updates import (
    ECOSYSTEM_REPOS,
    check_ecosystem_updates,
    load_review_config,
    render_review_markdown,
    summarize_updates,
)
from driftdriver.workgraph import (
    WorkgraphDirectoryConflictError,
    find_workgraph_dir,
    load_workgraph,
    resolve_workgraph_dir,
)

from ._helpers import (
    _collect_findings,
    _compute_loop_safety,
    _dedupe_strings,
    _ensure_update_followup_task,
    _maybe_auto_ensure_contracts,
    _normalize_actions,
    _parse_watch_repo,
    _parse_watch_report,
    _resolve_update_sources,
    _run_update_preflight,
    _update_errors,
    _wg_log_message,
    _wrapper_commands_available,
)


def _record_check_findings(
    *,
    plugins_json: dict[str, Any],
    task_id: str,
    project_dir: Path,
) -> None:
    """Record drift findings to lessons.db immediately. Non-blocking best-effort."""
    try:
        from driftdriver.reporting import record_event_immediate

        findings = _collect_findings(plugins_json)
        if not findings:
            return

        session_id = os.environ.get("WG_SESSION_ID", "")
        project = project_dir.name

        for lane, kind in findings:
            record_event_immediate(
                event_type="drift_finding",
                content=f"{lane}: {kind}",
                session_id=session_id,
                project=project,
                metadata={
                    "lane": lane,
                    "severity": kind,
                    "task_id": task_id,
                },
            )
    except Exception:
        pass


class ExitCode:
    ok = 0
    findings = 3
    usage = 2


OPTIONAL_PLUGINS = [
    "specdrift",
    "datadrift",
    "archdrift",
    "depsdrift",
    "uxdrift",
    "therapydrift",
    "fixdrift",
    "yagnidrift",
    "redrift",
]

INTERNAL_LANES: dict[str, str] = {
    "qadrift": "driftdriver.qadrift",
    "secdrift": "driftdriver.secdrift",
    "plandrift": "driftdriver.plandrift",
    "existdrift": "driftdriver.existdrift",
    "northstardrift": "driftdriver.northstardrift",
    "evolverdrift": "driftdriver.evolverdrift",
    "debatedrift": "driftdriver.debatedrift.lane",
    "modelrift": "driftdriver.modelrift",
    "surfacedrift": "driftdriver.surfacedrift",
}

LANE_STRATEGIES = ("auto", "fences", "all", "smart")
FULL_SUITE_TRIGGER_FENCES = {"redrift"}
FULL_SUITE_TRIGGER_PHRASES = (
    "full suite",
    "all lanes",
    "all drifts",
    "all tools",
    "run every drift",
    "complex app",
    "complex application",
    "app redo",
    "data redo",
)
COMPLEXITY_KEYWORDS = (
    "rewrite",
    "rebuild",
    "migration",
    "respec",
    "architecture",
    "frontend",
    "backend",
    "full-stack",
    "full stack",
    "schema",
    "database",
    "ux",
    "multi-agent",
)


def _run(cmd: list[str]) -> int:
    return subprocess.call(cmd)


def _ensure_wg_init(project_dir: Path) -> Path:
    """Ensure a Workgraph exists for the project, resolving the active graph dir.

    Uses :func:`resolve_workgraph_dir` so a hybrid repository — legacy
    ``.workgraph/`` residue next to the active ``.wg/`` — initializes or
    reuses the correct graph instead of blindly creating ``.workgraph``
    (which the wg CLI's cross-graph identity guard would refuse anyway).

    Returns the resolved graph directory; raises
    :class:`WorkgraphDirectoryConflictError` when the layout is ambiguous.
    """
    resolution = resolve_workgraph_dir(project_dir)
    if resolution.initialized:
        return resolution.path
    wg_dir = resolution.path
    subprocess.check_call(
        ["wg", "--dir", str(wg_dir), "init", "--model", "claude:opus"],
        cwd=str(project_dir),
    )
    return wg_dir


def _load_task(*, wg_dir: Path, task_id: str) -> dict[str, Any] | None:
    wg = load_workgraph(wg_dir)
    return wg.tasks.get(task_id)


def _task_has_fence(*, task: dict[str, Any] | None, fence: str) -> bool:
    if not task:
        return False
    desc = str(task.get("description") or "")
    return f"```{fence}" in desc


def _ordered_optional_plugins(policy_order: list[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in policy_order:
        plugin = str(raw or "").strip()
        if plugin in OPTIONAL_PLUGINS and plugin not in seen:
            ordered.append(plugin)
            seen.add(plugin)
    for plugin in OPTIONAL_PLUGINS:
        if plugin not in seen:
            ordered.append(plugin)
    return ordered


def _plugin_supports_json(plugin: str) -> bool:
    return plugin != "uxdrift"


def _extract_contract_int(*, description: str, key: str) -> int | None:
    m = re.search(rf"(?m)^\s*{re.escape(key)}\s*=\s*(\d+)\b", description)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def _task_text(task: dict[str, Any] | None) -> str:
    if not task:
        return ""
    title = str(task.get("title") or "")
    desc = str(task.get("description") or "")
    tags = task.get("tags")
    tags_text = ""
    if isinstance(tags, list):
        tags_text = " ".join(str(t) for t in tags)
    return f"{title}\n{tags_text}\n{desc}".lower()


def _should_run_full_suite(*, task: dict[str, Any] | None) -> tuple[bool, list[str]]:
    if not task:
        return (False, [])

    reasons: list[str] = []
    desc = str(task.get("description") or "")
    text = _task_text(task)

    for fence in sorted(FULL_SUITE_TRIGGER_FENCES):
        if _task_has_fence(task=task, fence=fence):
            reasons.append(f"{fence} fence declared")

    phrase_hits = [p for p in FULL_SUITE_TRIGGER_PHRASES if p in text]
    if phrase_hits:
        reasons.append(f"explicit full-suite intent ({', '.join(phrase_hits[:3])})")

    complexity_points = 0
    blocked_by = task.get("blocked_by")
    if isinstance(blocked_by, list) and len(blocked_by) >= 3:
        complexity_points += 1
        reasons.append(f"{len(blocked_by)} upstream dependencies")

    max_files = _extract_contract_int(description=desc, key="max_files")
    if max_files is not None and max_files >= 30:
        complexity_points += 1
        reasons.append(f"wg-contract max_files={max_files}")

    max_loc = _extract_contract_int(description=desc, key="max_loc")
    if max_loc is not None and max_loc >= 1000:
        complexity_points += 1
        reasons.append(f"wg-contract max_loc={max_loc}")

    keyword_hits = [kw for kw in COMPLEXITY_KEYWORDS if kw in text]
    if len(keyword_hits) >= 2:
        complexity_points += 1
        reasons.append(f"complexity keywords ({', '.join(keyword_hits[:3])})")

    if phrase_hits:
        return (True, reasons)
    if any(_task_has_fence(task=task, fence=f) for f in FULL_SUITE_TRIGGER_FENCES):
        return (True, reasons)
    if complexity_points >= 2:
        return (True, reasons)
    return (False, [])


def _select_optional_plugins(
    *,
    task: dict[str, Any] | None,
    ordered_plugins: list[str],
    lane_strategy: str,
    wg_dir: Path | None = None,
) -> tuple[set[str], dict[str, Any]]:
    strategy = str(lane_strategy or "auto").strip().lower()
    if strategy not in LANE_STRATEGIES:
        strategy = "auto"

    if strategy == "smart":
        if wg_dir is None:
            strategy = "auto"
        else:
            evidence = gather_evidence(wg_dir)
            # Smart routing: rule-based evidence routing
            decision = rule_based_routing(evidence)
            selected = set(decision.selected_lanes)
            lane_plan = {
                "strategy": "smart",
                "full_suite": False,
                "reasons": ["smart routing via evidence package"],
                "selected_plugins": [p for p in ordered_plugins if p in selected],
                "plugin_reasons": decision.reasoning,
            }
            return (selected, lane_plan)

    selected: set[str] = set()
    plugin_reasons: dict[str, str] = {}
    for plugin in ordered_plugins:
        if _task_has_fence(task=task, fence=plugin):
            selected.add(plugin)
            plugin_reasons[plugin] = "task fence"

    full_suite = False
    full_suite_reasons: list[str] = []
    if strategy == "all":
        full_suite = True
        full_suite_reasons = ["lane strategy forced all optional plugins"]
    elif strategy == "auto":
        full_suite, full_suite_reasons = _should_run_full_suite(task=task)

    if full_suite:
        for plugin in ordered_plugins:
            if plugin in selected:
                plugin_reasons[plugin] = f"{plugin_reasons[plugin]} + preflight full-suite"
            else:
                plugin_reasons[plugin] = "preflight full-suite"
            selected.add(plugin)

    lane_plan = {
        "strategy": strategy,
        "full_suite": full_suite,
        "reasons": list(full_suite_reasons),
        "selected_plugins": [p for p in ordered_plugins if p in selected],
        "plugin_reasons": {
            p: plugin_reasons.get(p, "not selected")
            for p in OPTIONAL_PLUGINS
        },
    }
    return (selected, lane_plan)


def _plugin_cmd(
    *,
    plugin: str,
    plugin_bin: Path,
    project_dir: Path,
    task_id: str,
    want_json: bool,
    write_log: bool,
) -> list[str]:
    if plugin == "uxdrift":
        cmd = [str(plugin_bin), "wg", "--dir", str(project_dir), "check", "--task", task_id]
    else:
        cmd = [str(plugin_bin), "--dir", str(project_dir)]
        if want_json and _plugin_supports_json(plugin):
            cmd.append("--json")
        cmd.extend(["wg", "check", "--task", task_id])
    if write_log:
        cmd.append("--write-log")
    # NOTE: --create-followups is intentionally NOT passed to external lanes.
    # Followup tasks are created by driftdriver itself (via guarded_add_drift_task)
    # after parsing the lane's JSON output, enforcing authority budgets, dedup,
    # and directive audit trail.
    return cmd


def _create_followups_from_findings(
    *,
    validated: Any,
    plugin: str,
    task_id: str,
    wg_dir: Path,
) -> None:
    """Create followup tasks from validated lane findings via guarded_add_drift_task.

    Only actionable severities (warning, error, critical) produce followups.
    This replaces the previous pattern where external lanes called ``wg add``
    directly, bypassing authority budgets, dedup, and directive audit trail.
    """
    from driftdriver.drift_task_guard import guarded_add_drift_task

    for finding in validated.findings:
        if finding.severity not in ("warning", "error", "critical"):
            continue
        tag = finding.tags[0] if finding.tags else finding.severity
        followup_id = f"{plugin}-{tag}-{task_id}"
        title = f"{plugin}: {finding.message[:80]}"
        guarded_add_drift_task(
            wg_dir=wg_dir,
            task_id=followup_id,
            title=title,
            description=finding.message,
            after=task_id,
            lane_tag=plugin.replace("drift", ""),
        )


def _run_optional_plugin_json(
    *,
    plugin: str,
    enabled: bool,
    wg_dir: Path,
    project_dir: Path,
    task_id: str,
    mode: str,
    force_write_log: bool,
    force_create_followups: bool,
) -> dict[str, Any]:
    plugin_bin = wg_dir / plugin
    if not plugin_bin.exists():
        return {"ran": False, "exit_code": 0, "report": None}
    if not enabled:
        return {"ran": False, "exit_code": 0, "report": None}

    write_log, create_followups = _mode_flags(mode=mode, plugin=plugin)
    write_log = write_log or force_write_log
    create_followups = create_followups or force_create_followups
    cmd = _plugin_cmd(
        plugin=plugin,
        plugin_bin=plugin_bin,
        project_dir=project_dir,
        task_id=task_id,
        want_json=True,
        write_log=write_log,
    )
    proc = subprocess.run(cmd, text=True, capture_output=True)
    rc = int(proc.returncode)
    if rc in (ExitCode.ok, ExitCode.findings):
        if _plugin_supports_json(plugin):
            try:
                report: Any = json.loads(proc.stdout or "{}")
            except Exception:
                report = {"raw": proc.stdout}
            # Validate against lane plugin contract
            from driftdriver.lane_contract import validate_lane_output

            validated = validate_lane_output(proc.stdout or "")
            if validated is not None:
                report["_contract_valid"] = True
                report["_lane_result"] = {
                    "lane": validated.lane,
                    "findings_count": len(validated.findings),
                    "exit_code": validated.exit_code,
                    "summary": validated.summary,
                }
                # Create followup tasks through the directive interface
                # instead of letting the external lane do it directly.
                if create_followups:
                    _create_followups_from_findings(
                        validated=validated,
                        plugin=plugin,
                        task_id=task_id,
                        wg_dir=wg_dir,
                    )
            else:
                report["_contract_valid"] = False
            return {"ran": True, "exit_code": rc, "report": report}
        return {"ran": True, "exit_code": rc, "report": None}

    # Optional plugins are best-effort: preserve an error report, but do not fail unified checks.
    err_report = {
        "error": f"{plugin} failed",
        "exit_code": rc,
        "stderr": (proc.stderr or "")[:4000],
    }
    return {"ran": True, "exit_code": 0, "report": err_report}


def _run_optional_plugin_text(
    *,
    plugin: str,
    enabled: bool,
    wg_dir: Path,
    project_dir: Path,
    task_id: str,
    mode: str,
    force_write_log: bool,
    force_create_followups: bool,
) -> int:
    plugin_bin = wg_dir / plugin
    if not plugin_bin.exists():
        return 0
    if not enabled:
        return 0

    write_log, _create_followups = _mode_flags(mode=mode, plugin=plugin)
    write_log = write_log or force_write_log
    # Text mode: followups are not created (no structured output to parse).
    # Only JSON mode routes findings through guarded_add_drift_task.
    cmd = _plugin_cmd(
        plugin=plugin,
        plugin_bin=plugin_bin,
        project_dir=project_dir,
        task_id=task_id,
        want_json=False,
        write_log=write_log,
    )
    rc = int(_run(cmd))
    if rc in (ExitCode.ok, ExitCode.findings):
        return rc
    print(f"note: {plugin} failed (exit {rc}); continuing", file=sys.stderr)
    return 0


def _run_internal_lane(
    *,
    lane: str,
    project_dir: Path,
    wg_dir: Path | None = None,
) -> dict[str, Any]:
    """Run an internal drift lane via its run_as_lane() function.

    Returns the same dict shape as _run_optional_plugin_json so that
    internal lanes integrate seamlessly into the combined JSON output.
    Gated: only runs if the lane wrapper exists in wg_dir (when provided).
    Gracefully degrades: if the import or execution fails, returns
    a non-blocking error report.
    """
    module_path = INTERNAL_LANES.get(lane)
    if not module_path:
        return {"ran": False, "exit_code": 0, "report": None}

    # Gate: only run if the lane wrapper exists in .workgraph/
    if wg_dir is not None:
        lane_wrapper = wg_dir / lane
        if not lane_wrapper.exists():
            return {"ran": False, "exit_code": 0, "report": None}

    try:
        mod = importlib.import_module(module_path)
        result = mod.run_as_lane(project_dir)
    except Exception as exc:
        print(f"note: internal lane {lane} failed: {exc}", file=sys.stderr)
        return {
            "ran": True,
            "exit_code": 0,
            "report": {
                "error": f"{lane} internal invocation failed",
                "detail": str(exc)[:4000],
            },
        }

    # Convert LaneResult to the same report dict shape that external
    # plugins produce after JSON parsing + contract validation.
    findings_dicts = [
        {
            "message": f.message,
            "severity": f.severity,
            "file": f.file,
            "line": f.line,
            "tags": list(f.tags),
        }
        for f in result.findings
    ]
    exit_code = result.exit_code
    # Map lane exit codes: non-zero with findings → ExitCode.findings
    if exit_code != 0 and result.findings:
        exit_code = ExitCode.findings

    report: dict[str, Any] = {
        "lane": result.lane,
        "findings": findings_dicts,
        "exit_code": exit_code,
        "summary": result.summary,
        "_contract_valid": True,
        "_lane_result": {
            "lane": result.lane,
            "findings_count": len(result.findings),
            "exit_code": exit_code,
            "summary": result.summary,
        },
    }
    return {"ran": True, "exit_code": exit_code, "report": report}


def _count_contract_compliance(plugins_json: dict) -> dict[str, Any]:
    """Count contract compliance across all plugins."""
    total = 0
    valid = 0
    invalid_lanes: list[str] = []
    for name, data in plugins_json.items():
        report = data.get("report")
        if not isinstance(report, dict):
            continue
        if not data.get("ran"):
            continue
        total += 1
        if report.get("_contract_valid"):
            valid += 1
        else:
            invalid_lanes.append(name)
    return {
        "total_checked": total,
        "contract_valid": valid,
        "contract_invalid": len(invalid_lanes),
        "invalid_lanes": invalid_lanes,
    }


def _mode_flags(*, mode: str, plugin: str) -> tuple[bool, bool]:
    """
    Returns (write_log, create_followups) for a plugin under the policy mode.
    """

    m = str(mode or "redirect").strip().lower()
    if m == "observe":
        return (False, False)
    if m == "advise":
        return (True, False)
    if m == "redirect":
        return (True, True)
    if m == "heal":
        if plugin == "therapydrift":
            return (True, True)
        return (True, False)
    if m == "breaker":
        return (True, False)
    return (True, True)


def _ensure_breaker_task(*, wg_dir: Path, task_id: str, actor: Any = None) -> str:
    """
    Create deterministic breaker escalation task if missing.
    Returns the task id.
    """
    from driftdriver.drift_task_guard import guarded_add_drift_task

    breaker_id = f"drift-breaker-{task_id}"
    ts = datetime.now(timezone.utc).isoformat()
    desc = (
        "Circuit-breaker escalation for repeated drift.\n\n"
        f"Origin task: {task_id}\n"
        f"Triggered at: {ts}\n\n"
        "Run a bounded recovery pass:\n"
        "- review open drift follow-ups\n"
        "- tighten wg-contract touch scope\n"
        "- close or merge stale remediation tasks\n"
        "- re-run `./.workgraph/drifts check --task "
        + task_id
        + " --write-log --create-followups`\n"
    )
    guarded_add_drift_task(
        wg_dir=wg_dir,
        task_id=breaker_id,
        title=f"breaker: {task_id}",
        description=desc,
        lane_tag="breaker",
        after=task_id,
        actor=actor,
    )
    return breaker_id


def _ensure_gate_waived_followup(
    *,
    wg_dir: Path,
    task_id: str,
    blocking_count: int,
    consecutive: int,
    actor: Any = None,
) -> str:
    """Create a followup task when a gate is degraded to advisory after repeated failures."""
    from driftdriver.drift_task_guard import guarded_add_drift_task

    waived_id = f"gate-waived-{task_id}"
    ts = datetime.now(timezone.utc).isoformat()
    desc = (
        "Enforcement gate degraded to advisory after repeated failures.\n\n"
        f"Origin task: {task_id}\n"
        f"Triggered at: {ts}\n"
        f"Consecutive failures: {consecutive}\n"
        f"Blocking findings waived: {blocking_count}\n\n"
        "The graph gate was waived to prevent deadlock. Review and address the "
        "outstanding drift, then re-run the gate to confirm it passes:\n"
        "- review the blocking findings in the gate check output\n"
        "- fix the drift or explicitly accept the risk\n"
        "- re-run `./.workgraph/drifts check --task "
        + task_id
        + " --gate --json` to reset the failure counter\n"
    )
    guarded_add_drift_task(
        wg_dir=wg_dir,
        task_id=waived_id,
        title=f"gate waived: {task_id}",
        description=desc,
        lane_tag="gate",
        after=task_id,
        actor=actor,
    )
    return waived_id


_GATE_BLOCK_RANK = SEVERITY_RANK["warning"]
_SEVERITY_ALIASES = {
    "warn": "warning",
    "warning": "warning",
    "err": "error",
    "error": "error",
    "critical": "critical",
    "crit": "critical",
    "fatal": "critical",
    "info": "info",
    "informational": "info",
    "note": "info",
    "low": "info",
    "minor": "info",
}


def _gate_blocks(plugins_json: dict[str, Any] | None) -> tuple[bool, int]:
    """Return ``(blocks, blocking_count)`` for gate mode.

    Gate mode passes the graph unless a finding is at/above ``warning``
    severity, so advisory ``info``-level findings do not fail a gate node.
    Several lanes emit ``warn`` (not ``warning``); it is normalised here.
    """
    blocking = 0
    for pdata in (plugins_json or {}).values():
        if not isinstance(pdata, dict):
            continue
        report = pdata.get("report")
        if not isinstance(report, dict):
            continue
        for finding in report.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            token = str(finding.get("severity", "info")).strip().lower()
            sev = _SEVERITY_ALIASES.get(token, "info")
            if SEVERITY_RANK.get(sev, 0) >= _GATE_BLOCK_RANK:
                blocking += 1
    return (blocking > 0), blocking


def _gate_failures_path(wg_dir: Path, task_id: str) -> Path:
    """Path to the per-task consecutive-failure counter file."""
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in str(task_id))
    return wg_dir / ".gate-failures" / f"{safe or 'unknown'}.json"


def _read_gate_failures(wg_dir: Path, task_id: str) -> int:
    """Read the consecutive-failure count, failing open (0) on any error.

    A corrupt or unreadable state file returns 0 rather than raising, so a
    bad state file cannot itself deadlock the gate (it just grants a fresh
    budget of attempts). Counter integrity is best-effort by design.
    """
    path = _gate_failures_path(wg_dir, task_id)
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return int(data.get("consecutive_failures", 0))
    except Exception:
        return 0


def _write_gate_failures(wg_dir: Path, task_id: str, n: int) -> None:
    """Atomically persist the consecutive-failure count for a task."""
    d = wg_dir / ".gate-failures"
    d.mkdir(parents=True, exist_ok=True)
    path = _gate_failures_path(wg_dir, task_id)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"task_id": task_id, "consecutive_failures": int(n)}, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def _reset_gate_failures(wg_dir: Path, task_id: str) -> None:
    """Delete the failure counter (called on gate pass)."""
    try:
        _gate_failures_path(wg_dir, task_id).unlink(missing_ok=True)
    except Exception:
        pass


def _ensure_gate_ceiling_followup(
    *,
    wg_dir: Path,
    task_id: str,
    degrades: int,
    ceiling: int,
    actor: Any = None,
) -> str:
    """Create the repo-level escalation followup when the degrade ceiling is
    crossed. Idempotent per repo (fixed id), flagged high-priority via title
    and tags so it reads above the normal waived-gate followups."""
    from driftdriver.drift_task_guard import guarded_add_drift_task

    ceiling_id = "gate-degrade-ceiling"
    ts = datetime.now(timezone.utc).isoformat()
    desc = (
        "Repo gate-degrade ceiling crossed: waived drift has accumulated past "
        f"the configured ceiling.\n\n"
        f"Last origin task: {task_id}\n"
        f"Degrades recorded: {degrades} (ceiling {ceiling})\n"
        f"Triggered at: {ts}\n\n"
        "Speedrift was flipped to observe: autonomous dispatch is halted until "
        "this is addressed. The gate exit remains advisory so the graph cannot "
        "deadlock. To re-arm:\n"
        "- review the waived drift across the repo's gate-waived followups\n"
        "- fix the drift or explicitly accept the risk\n"
        "- clear the ledger with driftdriver.gate_degrade.reset_repo_degrades\n"
        "- flip speedrift back to autonomous/supervise with an active lease\n"
    )
    guarded_add_drift_task(
        wg_dir=wg_dir,
        task_id=ceiling_id,
        title=f"HIGH PRIORITY: repo gate-degrade ceiling crossed ({degrades}/{ceiling})",
        description=desc,
        lane_tag="gate",
        actor=actor,
        extra_tags=["priority:high", "escalation"],
    )
    return ceiling_id


def _flip_speedrift_to_observe(*, wg_dir: Path, degrades: int, ceiling: int) -> None:
    """Circuit-break: flip speedrift to observe so autonomous dispatch halts.
    Best-effort by the same rule as every gate side effect: a control-state
    failure must never turn the escape hatch into a graph deadlock."""
    from driftdriver.speedriftd_state import write_control_state

    write_control_state(
        wg_dir.parent,
        mode="observe",
        source="gate-degrade-ceiling",
        reason=f"repo degrade ceiling crossed ({degrades}/{ceiling}); autonomous dispatch halted",
    )


def _apply_gate_with_escape(
    *,
    wg_dir: Path,
    task_id: str | None,
    blocks: bool,
    blocking_count: int,
    max_failures: int,
    actor: Any = None,
) -> dict[str, Any]:
    """Apply the gate escape-hatch logic and return the outcome.

    Returns a dict with ``degraded`` (bool), ``consecutive_failures`` (int), and
    ``exit_code`` (int). On a blocking finding below the threshold the gate
    fails (non-zero); at/above the threshold it degrades to advisory (exit 0)
    so ``--after`` dependents are unblocked. The degrade is loud: it logs and
    creates a followup task so waived drift is tracked. A gate pass resets the
    counter.
    """
    if not task_id:
        return {
            "degraded": False,
            "consecutive_failures": 0,
            "exit_code": ExitCode.findings if blocks else ExitCode.ok,
            "waived_followup": None,
        }

    if not blocks:
        _reset_gate_failures(wg_dir, task_id)
        return {
            "degraded": False,
            "consecutive_failures": 0,
            "exit_code": ExitCode.ok,
            "waived_followup": None,
        }

    n = _read_gate_failures(wg_dir, task_id) + 1
    _write_gate_failures(wg_dir, task_id, n)

    if n >= max_failures:
        waived_id = None
        # Side-effects fire only on the threshold crossing (not every
        # subsequent degraded run) to avoid log spam; the followup task is
        # idempotent regardless. They are best-effort: if logging or followup
        # creation throws, we MUST still return exit 0 — otherwise the escape
        # hatch would deadlock the graph via its own "loud" side-effect.
        if n == max_failures:
            try:
                _wg_log_message(
                    wg_dir=wg_dir,
                    task_id=task_id,
                    message=f"gate degraded to advisory after {n} consecutive failures: {blocking_count} blocking finding(s)",
                )
                waived_id = _ensure_gate_waived_followup(
                    wg_dir=wg_dir,
                    task_id=task_id,
                    blocking_count=blocking_count,
                    consecutive=n,
                    actor=actor,
                )
            except Exception:
                waived_id = None
        # Per-repo ceiling: every degrade increments the repo ledger. At/over
        # the ceiling the degrade STILL fires (the exit code below stays 0 --
        # the ceiling bounds autonomy, never deadlock-safety) but escalates:
        # loud log + high-priority ceiling followup + speedrift flipped to
        # observe so autonomous dispatch halts. All best-effort by the same
        # rule: a failing side effect must not turn the escape hatch into a
        # graph deadlock.
        from driftdriver.gate_degrade import load_repo_degrade_ceiling, record_repo_degrade

        ceiling = load_repo_degrade_ceiling(wg_dir)
        repo = record_repo_degrade(wg_dir, task_id, ceiling=ceiling)
        escalated = False
        if repo["crossed"]:
            try:
                _count_str = str(repo["count"]) + "/" + str(ceiling)
                _wg_log_message(
                    wg_dir=wg_dir,
                    task_id=task_id,
                    message=(
                        "repo gate-degrade ceiling crossed ("
                        + _count_str
                        + "): speedrift flipped to observe, autonomous dispatch halted; "
                        + "gate exit remains advisory (deadlock-safe)"
                    ),
                )
                _ensure_gate_ceiling_followup(
                    wg_dir=wg_dir,
                    task_id=task_id,
                    degrades=repo["count"],
                    ceiling=ceiling,
                    actor=actor,
                )
                _flip_speedrift_to_observe(
                    wg_dir=wg_dir, degrades=repo["count"], ceiling=ceiling
                )
                escalated = True
            except Exception:
                escalated = False
        return {
            "degraded": True,
            "consecutive_failures": n,
            "exit_code": ExitCode.ok,
            "waived_followup": waived_id,
            "repo_degrades": repo["count"],
            "repo_ceiling": ceiling,
            "escalated": escalated,
        }

    return {
        "degraded": False,
        "consecutive_failures": n,
        "exit_code": ExitCode.findings,
        "waived_followup": None,
    }


def cmd_check(args: argparse.Namespace) -> int:
    if not args.task:
        print("error: --task is required", file=sys.stderr)
        return ExitCode.usage

    # Gate mode: severity-thresholded exit for graph gate-node verify commands.
    # Forces the JSON collection path so per-finding severities are available.
    gate_mode = bool(getattr(args, "gate", False))
    explicit_json = bool(args.json)
    if gate_mode:
        args.json = True

    try:
        wg_dir = find_workgraph_dir(Path(args.dir) if args.dir else None)
    except WorkgraphDirectoryConflictError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return ExitCode.usage
    project_dir = wg_dir.parent
    task_id = str(args.task)
    policy = load_drift_policy(wg_dir)
    # Repeat-ignoring escalation: surface findings flagged+ignored repeatedly as
    # follow-up tasks so they inform the next graph work instead of accumulating
    # silently in the outcome ledger. Advisory only; never blocks the check.
    try:
        from driftdriver.drift_task_guard import escalate_repeated_findings

        escalate_repeated_findings(wg_dir=wg_dir, enforcement_cfg=policy.enforcement)
    except Exception:
        pass
    ordered_plugins = _ordered_optional_plugins(policy.order)
    try:
        repo_auto_update = auto_update_for_repo_changes(project_dir, wg_dir)
    except Exception as exc:
        repo_auto_update = {
            "enabled": True,
            "changed": False,
            "refreshed": False,
            "error": str(exc),
        }

    coredrift = wg_dir / "coredrift"
    if not coredrift.exists():
        graph_dir_name = wg_dir.name
        print(
            f"error: {graph_dir_name}/coredrift not found; run driftdriver install first",
            file=sys.stderr,
        )
        return ExitCode.usage

    contract_ensure = _maybe_auto_ensure_contracts(wg_dir=wg_dir, project_dir=project_dir, policy=policy)

    task = _load_task(wg_dir=wg_dir, task_id=task_id)
    selected_plugins, lane_plan = _select_optional_plugins(
        task=task,
        ordered_plugins=ordered_plugins,
        lane_strategy=getattr(args, "lane_strategy", "auto"),
        wg_dir=wg_dir,
    )

    force_write_log = bool(args.write_log)
    force_create_followups = bool(args.create_followups)
    loop_safety = _compute_loop_safety(wg_dir=wg_dir, task_id=task_id, policy=policy)
    effective_force_create_followups = force_create_followups

    # Resolve actor — always present. Authority budgets gate follow-up creation.
    from driftdriver.actor import Actor
    actor_id = getattr(args, "actor_id", "") or os.environ.get("DRIFT_ACTOR_ID", "")
    actor_class = getattr(args, "actor_class", "") or os.environ.get("DRIFT_ACTOR_CLASS", "interactive")
    if not actor_id:
        actor_id = f"check-{os.getpid()}"
    check_actor = Actor(id=actor_id, actor_class=actor_class, name=actor_id)

    mode = policy.mode
    effective_mode = mode
    # Only block on structural graph problems (cycles, depth).
    # Queue count is handled by authority budgets in drift_task_guard.
    if loop_safety["followups_blocked"] and mode not in {"observe", "advise"}:
        effective_mode = "advise"
        effective_force_create_followups = False
        reason_text = ", ".join(loop_safety["reasons"]) or "graph safety guard"
        print(
            f"note: graph safety blocked follow-up creation ({reason_text}); running in advise mode",
            file=sys.stderr,
        )

    speed_write_log, speed_followups = _mode_flags(mode=effective_mode, plugin="coredrift")
    speed_write_log = speed_write_log or force_write_log
    speed_followups = speed_followups or effective_force_create_followups

    update_preflight = _run_update_preflight(
        wg_dir=wg_dir,
        policy=policy,
        task_id=task_id,
        write_log=speed_write_log,
        create_followups=effective_force_create_followups,
    )

    speed_cmd = [str(coredrift), "--dir", str(project_dir), "check", "--task", task_id]
    if speed_write_log:
        speed_cmd.append("--write-log")
    # NOTE: --create-followups is NOT passed to coredrift subprocess.
    # Followups are created by driftdriver from parsed JSON output.
    if args.json:
        # JSON mode: capture sub-tool outputs and emit a single combined JSON object.
        speed_cmd.append("--json")
        speed_proc = subprocess.run(speed_cmd, text=True, capture_output=True)
        speed_rc = int(speed_proc.returncode)
        if speed_rc not in (0, ExitCode.findings):
            sys.stderr.write(speed_proc.stderr or "")
            return speed_rc
        try:
            speed_report = json.loads(speed_proc.stdout or "{}")
        except Exception:
            speed_report = {"raw": speed_proc.stdout}

        # Create followup tasks from coredrift findings through the directive interface.
        if speed_followups:
            from driftdriver.lane_contract import validate_lane_output as _validate

            coredrift_validated = _validate(speed_proc.stdout or "")
            if coredrift_validated is not None:
                _create_followups_from_findings(
                    validated=coredrift_validated,
                    plugin="coredrift",
                    task_id=task_id,
                    wg_dir=wg_dir,
                )

        plugin_results: dict[str, dict[str, Any]] = {}
        rc_by_plugin: dict[str, int] = {"coredrift": speed_rc}
        for plugin in ordered_plugins:
            result = _run_optional_plugin_json(
                plugin=plugin,
                enabled=(plugin in selected_plugins),
                wg_dir=wg_dir,
                project_dir=project_dir,
                task_id=task_id,
                mode=effective_mode,
                force_write_log=force_write_log,
                force_create_followups=effective_force_create_followups,
            )
            plugin_results[plugin] = result
            rc_by_plugin[plugin] = int(result.get("exit_code", 0))

        # Run internal lanes via direct Python invocation (no subprocess).
        internal_results: dict[str, dict[str, Any]] = {}
        for lane in INTERNAL_LANES:
            il_result = _run_internal_lane(lane=lane, project_dir=project_dir, wg_dir=wg_dir)
            internal_results[lane] = il_result
            if il_result.get("ran"):
                rc_by_plugin[lane] = int(il_result.get("exit_code", 0))

        out_rc = (
            ExitCode.findings
            if any(rc == ExitCode.findings for rc in rc_by_plugin.values())
            else ExitCode.ok
        )
        plugins_json: dict[str, Any] = {
            "coredrift": {"ran": True, "exit_code": speed_rc, "report": speed_report},
        }
        for plugin in OPTIONAL_PLUGINS:
            result = plugin_results.get(plugin, {"ran": False, "exit_code": 0, "report": None})
            if plugin == "uxdrift":
                plugins_json[plugin] = {
                    "ran": bool(result.get("ran")),
                    "exit_code": int(result.get("exit_code", 0)),
                    "note": "no standardized json output yet",
                }
            else:
                plugins_json[plugin] = {
                    "ran": bool(result.get("ran")),
                    "exit_code": int(result.get("exit_code", 0)),
                    "report": result.get("report"),
                }

        # Add internal lane results into combined plugins dict.
        for lane in INTERNAL_LANES:
            il_result = internal_results.get(lane, {"ran": False, "exit_code": 0, "report": None})
            plugins_json[lane] = {
                "ran": bool(il_result.get("ran")),
                "exit_code": int(il_result.get("exit_code", 0)),
                "report": il_result.get("report"),
            }

        # Acceptance gate: deterministic verify-command check on the completed task.
        # Fires only when the task is in-progress (a completion attempt) — not on
        # pre_task or manual checks — and records a degrade on failure only then.
        try:
            from driftdriver.acceptance_gate import check_task as _acceptance_check
            _task_status = str((task or {}).get("status", "")).lower()
            _is_completion_attempt = _task_status in ("in-progress", "inprogress", "in_progress")
            _gate = _acceptance_check(wg_dir, task_id, record_degrade=_is_completion_attempt)
            plugins_json["acceptance_gate"] = {
                "ran": True,
                "exit_code": 1 if _gate.is_blocking else 0,
                "report": _gate.to_dict(),
            }
        except Exception as _gate_exc:
            plugins_json["acceptance_gate"] = {"ran": False, "exit_code": 0, "report": {"error": str(_gate_exc)}}

        # Enforcement quality gates — evaluate severity-based thresholds.
        enforcement_findings = collect_enforcement_findings(plugins_json)
        enforcement_result = evaluate_enforcement(policy, enforcement_findings)

        # Enforcement exit code can escalate but never downgrade the lane exit code.
        # Lane findings (exit 3) remain as-is; enforcement adds exit 1 (warn) or 2 (block).
        final_rc = out_rc
        if enforcement_result["exit_code"] == 2:
            final_rc = 2  # blocked
        elif enforcement_result["exit_code"] == 1 and final_rc == ExitCode.ok:
            final_rc = 1  # warnings only (no lane findings)

        # Gate mode: pass unless a warning+ finding is present, so a graph gate
        # node's --exec fails only on substantive drift, not advisory info.
        # The escape hatch degrades to advisory after N consecutive failures so
        # a perpetually-failing gate cannot deadlock downstream tasks.
        _g_degraded = False
        _g_consecutive = 0
        _g_waived = None
        if gate_mode:
            _g_blocks, _g_n = _gate_blocks(plugins_json)
            _gate_result = _apply_gate_with_escape(
                wg_dir=wg_dir,
                task_id=task_id,
                blocks=_g_blocks,
                blocking_count=_g_n,
                max_failures=max(1, getattr(args, "gate_max_failures", 3) or 3),
                actor=check_actor,
            )
            _g_degraded = _gate_result["degraded"]
            _g_consecutive = _gate_result["consecutive_failures"]
            _g_waived = _gate_result.get("waived_followup")
            final_rc = _gate_result["exit_code"]
        else:
            _g_blocks, _g_n = False, 0

        combined = {
            "task_id": task_id,
            "gate": {
                "enabled": gate_mode,
                "blocking": _g_blocks,
                "blocking_count": _g_n,
                "degraded": _g_degraded,
                "consecutive_failures": _g_consecutive,
                "waived_followup": _g_waived,
            },
            "exit_code": final_rc,
            "mode": mode,
            "effective_mode": effective_mode,
            "contract_auto_ensure": contract_ensure,
            "repo_auto_update": repo_auto_update,
            "loop_safety": loop_safety,
            "update_preflight": update_preflight,
            "lane_strategy": lane_plan["strategy"],
            "lane_plan": lane_plan,
            "policy_order": ordered_plugins,
            "plugins": plugins_json,
            "action_plan": _normalize_actions(plugins_json),
            "contract_compliance": _count_contract_compliance(plugins_json),
            "enforcement": enforcement_result,
        }
        if mode == "breaker" and final_rc == ExitCode.findings:
            breaker_id = _ensure_breaker_task(wg_dir=wg_dir, task_id=task_id, actor=check_actor)
            combined["breaker_task_id"] = breaker_id

        # Print enforcement warnings to stderr for visibility.
        for warning_msg in enforcement_result.get("warnings", []):
            print(warning_msg, file=sys.stderr)

        _record_check_findings(
            plugins_json=plugins_json,
            task_id=task_id,
            project_dir=project_dir,
        )
        # Save check snapshot for outcome feedback loop comparison at task-completing.
        try:
            from driftdriver.outcome_feedback import save_check_snapshot
            save_check_snapshot(wg_dir, task_id, combined)
        except Exception:
            pass
        if gate_mode and not explicit_json:
            if _g_degraded:
                print(
                    f"gate: waived — {_g_n} blocking finding(s) degraded to advisory "
                    f"after {_g_consecutive} consecutive failures"
                )
            else:
                verdict = "FAIL" if _g_blocks else "pass"
                print(f"gate: {verdict} — {_g_n} blocking finding(s)")
        else:
            print(json.dumps(combined, indent=2, sort_keys=False))
        return final_rc

    if repo_auto_update.get("refreshed"):
        print("note: refreshed Speedrift-managed repo guidance after repo change", file=sys.stderr)
    elif repo_auto_update.get("error"):
        print(f"note: Speedrift repo auto-update failed: {repo_auto_update['error']}", file=sys.stderr)

    speed_rc = _run(speed_cmd)
    if speed_rc not in (0, ExitCode.findings):
        return speed_rc

    if lane_plan["full_suite"]:
        reason_text = ", ".join(str(r) for r in lane_plan["reasons"]) or "preflight criteria matched"
        print(f"note: lane preflight selected full suite ({reason_text})", file=sys.stderr)

    rc_by_plugin: dict[str, int] = {"coredrift": speed_rc}
    for plugin in ordered_plugins:
        rc_by_plugin[plugin] = _run_optional_plugin_text(
            plugin=plugin,
            enabled=(plugin in selected_plugins),
            wg_dir=wg_dir,
            project_dir=project_dir,
            task_id=task_id,
            mode=effective_mode,
            force_write_log=force_write_log,
            force_create_followups=effective_force_create_followups,
        )

    # Run internal lanes (text path — print summary lines).
    # Collect structured results for enforcement evaluation.
    internal_plugins_json: dict[str, Any] = {}
    for lane in INTERNAL_LANES:
        il_result = _run_internal_lane(lane=lane, project_dir=project_dir, wg_dir=wg_dir)
        if not il_result.get("ran"):
            continue
        il_rc = int(il_result.get("exit_code", 0))
        if il_rc == ExitCode.findings:
            rc_by_plugin[lane] = il_rc
            report = il_result.get("report")
            summary = report.get("summary", "") if isinstance(report, dict) else ""
            print(f"{lane}: {summary}" if summary else f"{lane}: findings detected")
        elif il_result.get("ran"):
            rc_by_plugin[lane] = 0
            report = il_result.get("report")
            if isinstance(report, dict) and report.get("error"):
                print(f"note: {lane}: {report['error']}", file=sys.stderr)
        # Preserve structured result for enforcement regardless of exit code.
        internal_plugins_json[lane] = {
            "ran": bool(il_result.get("ran")),
            "exit_code": il_rc,
            "report": il_result.get("report"),
        }

    has_findings = any(rc == ExitCode.findings for rc in rc_by_plugin.values())

    # Bridge: translate attributed drift findings into WG evaluations.
    bridge_cfg = policy.bridge if hasattr(policy, "bridge") else {}
    if bridge_cfg.get("enabled", True):
        try:
            from driftdriver.wg_eval_bridge import bridge_findings_to_evaluations
            from speedrift_lane_sdk.lane_contract import LaneFinding as _BF, LaneResult as _BR

            bridge_lane_results = []
            for lane_name, lane_data in internal_plugins_json.items():
                report = lane_data.get("report")
                if isinstance(report, dict) and report.get("findings"):
                    findings = [
                        _BF(
                            message=f.get("message", ""),
                            severity=f.get("severity", "info"),
                            file=f.get("file", ""),
                            line=f.get("line", 0),
                            tags=f.get("tags", []),
                        )
                        for f in report["findings"]
                    ]
                    bridge_lane_results.append(_BR(
                        lane=lane_name,
                        findings=findings,
                        exit_code=int(lane_data.get("exit_code", 0)),
                        summary=report.get("summary", ""),
                    ))
            if bridge_lane_results:
                bridge_report = bridge_findings_to_evaluations(
                    project_dir,
                    bridge_lane_results,
                    min_severity=str(bridge_cfg.get("min_severity", "warning")),
                )
                if bridge_report.evaluations_written > 0:
                    print(f"bridge: wrote {bridge_report.evaluations_written} evaluation(s)")
        except Exception as exc:
            print(f"note: bridge failed: {exc}", file=sys.stderr)

    # Enforcement quality gates (text path) — evaluate internal lane findings.
    enforcement_findings = collect_enforcement_findings(internal_plugins_json)
    enforcement_result = evaluate_enforcement(policy, enforcement_findings)
    for warning_msg in enforcement_result.get("warnings", []):
        print(warning_msg, file=sys.stderr)

    if has_findings:
        # Build minimal plugin info for recording (text mode has no structured reports)
        text_plugins: dict[str, Any] = {}
        for plugin_name, rc in rc_by_plugin.items():
            if rc == ExitCode.findings:
                text_plugins[plugin_name] = {
                    "ran": True,
                    "exit_code": rc,
                    "report": {"findings": [{"kind": "drift_detected"}]},
                }
        _record_check_findings(
            plugins_json=text_plugins,
            task_id=task_id,
            project_dir=project_dir,
        )
        if mode == "breaker":
            _ensure_breaker_task(wg_dir=wg_dir, task_id=task_id, actor=check_actor)
        # Enforcement can escalate: blocked (2) overrides findings (3).
        if enforcement_result["exit_code"] == 2:
            return 2
        return ExitCode.findings

    # No lane findings, but enforcement might still warn or block.
    if enforcement_result["exit_code"] == 2:
        return 2
    if enforcement_result["exit_code"] == 1:
        return 1
    return ExitCode.ok


def cmd_updates(args: argparse.Namespace) -> int:
    wg_dir = find_workgraph_dir(Path(args.dir) if args.dir else None)
    policy = load_drift_policy(wg_dir)
    enabled = bool(policy.updates_enabled)
    force = bool(getattr(args, "force", False))

    if not enabled and not force:
        message = "Update checks disabled in drift-policy.toml ([updates].enabled = false)."
        if args.json:
            print(
                json.dumps(
                    {
                        "enabled": False,
                        "checked": False,
                        "skipped": True,
                        "has_updates": False,
                        "updates": [],
                        "errors": [],
                        "message": message,
                    },
                    indent=2,
                    sort_keys=False,
                )
            )
        else:
            print(message)
        return ExitCode.ok

    try:
        sources = _resolve_update_sources(
            wg_dir=wg_dir,
            config_path=getattr(args, "config", None),
            watch_repo_specs=list(getattr(args, "watch_repo", []) or []),
            watch_user_specs=list(getattr(args, "watch_user", []) or []),
            watch_report_specs=list(getattr(args, "watch_report", []) or []),
            report_keyword_specs=list(getattr(args, "report_keyword", []) or []),
            user_repo_limit=getattr(args, "user_repo_limit", None),
        )
    except Exception as e:
        print(f"update source configuration error: {e}", file=sys.stderr)
        return ExitCode.usage

    interval = int(policy.updates_check_interval_seconds)
    if interval < 0:
        interval = 0
    result = check_ecosystem_updates(
        wg_dir=wg_dir,
        interval_seconds=interval,
        force=force,
        repos=sources["repos"],
        users=sources["users"],
        reports=sources["reports"],
        report_keywords=sources["report_keywords"],
        user_repo_limit=int(sources["user_repo_limit"]),
    )
    errors = _update_errors(result)
    has_updates = bool(result.get("has_updates"))
    has_discoveries = bool(result.get("has_discoveries"))
    has_findings = has_updates or has_discoveries

    review_path = getattr(args, "write_review", "")
    if review_path:
        try:
            review_out = Path(str(review_path))
            review_out.parent.mkdir(parents=True, exist_ok=True)
            review_out.write_text(render_review_markdown(result), encoding="utf-8")
        except Exception as e:
            print(f"note: could not write review markdown ({review_path}): {e}", file=sys.stderr)

    if args.json:
        output: dict[str, Any] = {
            "enabled": enabled,
            "checked": True,
            "force": force,
            "skipped": bool(result.get("skipped")),
            "checked_at": result.get("checked_at"),
            "interval_seconds": int(result.get("interval_seconds", interval)),
            "elapsed_seconds": int(result.get("elapsed_seconds", 0)),
            "has_updates": has_updates,
            "has_discoveries": has_discoveries,
            "has_findings": has_findings,
            "updates": result.get("updates") or [],
            "user_findings": result.get("user_findings") or [],
            "report_findings": result.get("report_findings") or [],
            "errors": errors,
            "sources": {
                "config_exists": bool(sources.get("config_exists")),
                "config_path": str(sources.get("config_path") or ""),
                "repos": len(sources.get("repos") or {}),
                "users": len(sources.get("users") or []),
                "reports": len(sources.get("reports") or []),
            },
        }
        if has_findings:
            output["summary"] = summarize_updates(result)
        print(json.dumps(output, indent=2, sort_keys=False))
        return ExitCode.findings if has_findings else ExitCode.ok

    if bool(result.get("skipped")):
        elapsed = int(result.get("elapsed_seconds", 0))
        interval_seconds = int(result.get("interval_seconds", interval))
        print(f"Update check skipped: interval not elapsed ({elapsed}s < {interval_seconds}s).")
    elif has_findings:
        print(summarize_updates(result))
    else:
        print("No ecosystem updates detected.")

    if errors:
        print("Update check errors:", file=sys.stderr)
        for error in errors[:6]:
            print(f"- {error}", file=sys.stderr)

    return ExitCode.findings if has_findings else ExitCode.ok
