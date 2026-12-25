#!/usr/bin/env python3
"""Deterministic acceptance-criteria gate for workgraph task completion.

The gate runs a task's ``verify`` commands (from its wg-contract block) before
``wg done`` sticks. If any verify command fails, completion is blocked. An
operator can degrade (override) up to a per-repo ceiling, after which the gate
hard-blocks until reset.

Model-mediated split:
  - Code owns: running verify commands, checking exit codes, counting degrades.
  - Model owns: semantic acceptance criteria (prose like "the implementation is
    clean") — those are advisory, handled by the critic, not this gate.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Default per-repo degrade ceiling. Overridable via drift-policy.toml:
#   [acceptance]
#   degrade_ceiling = 5
DEFAULT_DEGRADE_CEILING = 3


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class CriterionResult:
    """Result of checking one acceptance criterion (verify command)."""

    command: str
    passed: bool
    exit_code: int | None = None
    stderr: str = ""

    @property
    def summary(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        detail = f" (exit {self.exit_code})" if self.exit_code is not None else ""
        return f"[{status}] {self.command}{detail}"


@dataclass
class GateResult:
    """Overall gate verdict for a task."""

    status: str  # "pass" | "blocked" | "degraded" | "no_criteria" | "malformed_contract"
    task_id: str
    results: list[CriterionResult] = field(default_factory=list)
    degrade_count: int = 0
    degrade_ceiling: int = 3
    reason: str = ""
    contract_drift: bool = False

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def total_count(self) -> int:
        return len(self.results)

    @property
    def is_blocking(self) -> bool:
        """True when the gate blocks completion (blocked / malformed_contract)."""
        return self.status in ("blocked", "malformed_contract")

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "task_id": self.task_id,
            "passed": self.passed_count,
            "total": self.total_count,
            "degrade_count": self.degrade_count,
            "degrade_ceiling": self.degrade_ceiling,
            "contract_drift": self.contract_drift,
            "reason": self.reason,
            "results": [
                {"command": r.command, "passed": r.passed, "exit_code": r.exit_code}
                for r in self.results
            ],
        }


# ---------------------------------------------------------------------------
# Degrade state (per-repo)
# ---------------------------------------------------------------------------


def _degrade_state_path(repo: Path) -> Path:
    """Path to the per-repo degrade counter file.

    Resolves against the ACTIVE graph dir: ``.wg`` preferred, legacy
    ``.workgraph`` accepted (hybrid repos keep residue in .workgraph but the
    live graph is .wg).
    """
    wg = repo / ".wg"
    if not wg.exists():
        wg = repo / ".workgraph"
    return wg / "service" / "acceptance-degrade.json"


def _degrade_quarantine_path(repo: Path) -> Path:
    """Marker file: present while the degrade state was quarantined as corrupt.

    While this marker exists the gate fails closed (hard block) for the repo
    until an operator runs `driftdriver acceptance reset`. This prevents the
    CRIT-1 fail-open: corrupt/missing-content state can never silently
    restore a task's degrade budget.
    """
    return _degrade_state_path(repo).with_suffix(".quarantine")


def _degrade_lock_path(repo: Path) -> Path:
    return _degrade_state_path(repo).with_suffix(".lock")


@contextlib.contextmanager
def _degrade_lock(repo: Path):
    """Serialize the degrade read-modify-write cycle (CRIT-2).

    flock-based: releases automatically on process death, so a crashed
    holder cannot wedge the gate. Advisory, same-uid — the threat model is
    lost updates between concurrent completions, not hostile locking.
    """
    path = _degrade_lock_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def load_degrade_state(repo: Path) -> dict[str, int] | None:
    """Load the per-repo degrade counter: {task_id: degrade_count}.

    Returns None when the state is quarantined (corrupt or previously
    corrupt): the caller must fail closed, not treat it as a fresh budget.
    On corruption the offending file is renamed to
    ``acceptance-degrade.json.corrupt-<timestamp>`` for inspection and a
    quarantine marker is left behind; only `reset_degrade` clears it.
    """
    state_path = _degrade_state_path(repo)
    if _degrade_quarantine_path(repo).exists():
        return None
    if not state_path.exists():
        return {}
    try:
        state = json.loads(state_path.read_text())
    except (json.JSONDecodeError, OSError):
        # CRIT-1 remediation: quarantine + fail closed. Never silently
        # reset the budget — that is the outcome the ceiling exists to
        # prevent.
        ts = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
        try:
            state_path.rename(state_path.with_name(f"{state_path.name}.corrupt-{ts}"))
        except OSError:
            pass
        try:
            _degrade_quarantine_path(repo).write_text(
                f"quarantined {dt.datetime.now().isoformat()}\n", encoding="utf-8"
            )
        except OSError:
            pass
        return None
    if not isinstance(state, dict):
        return {}
    return {str(k): int(v) for k, v in state.items() if isinstance(v, (int, float))}


def save_degrade_state(repo: Path, state: dict[str, int]) -> None:
    """Persist the per-repo degrade counter atomically (tmp + replace)."""
    path = _degrade_state_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def reset_degrade(repo: Path, task_id: str | None = None) -> int:
    """Reset degrade count for a task (or all tasks if None). Returns count reset.

    Also clears any quarantine marker: reset is the operator escape from the
    fail-closed state left by a corrupt state file.
    """
    with _degrade_lock(repo):
        quarantine = _degrade_quarantine_path(repo)
        was_quarantined = quarantine.exists()
        state = load_degrade_state(repo)
        if state is None:
            state = {}
        if task_id:
            count = state.pop(task_id, 0)
            save_degrade_state(repo, state)
        else:
            count = len(state)
            save_degrade_state(repo, {})
        if was_quarantined or not task_id:
            # Clear the marker on full reset, and on task reset if present
            # (a quarantined repo has no live budget to selectively clear).
            try:
                quarantine.unlink()
            except FileNotFoundError:
                pass
        return 1 if (task_id and count) else count


def _policy_path(repo: Path) -> Path:
    """Path to the repo's drift-policy.toml (same wg-dir resolution as the
    degrade state file: .wg preferred, .workgraph accepted as legacy)."""
    wg = repo / ".wg"
    if not wg.exists():
        wg = repo / ".workgraph"
    return wg / "drift-policy.toml"


def _load_ceiling(repo: Path) -> int:
    """Load the degrade ceiling from drift-policy.toml ``[acceptance]``.

    Falls back to ``DEFAULT_DEGRADE_CEILING`` when the policy file, the
    section, or the key is missing, when the file is unreadable/corrupt, or
    when the value is invalid (non-integer or < 1 — a zero ceiling would
    silently make the gate un-degradable, which is not a sane config).
    """
    path = _policy_path(repo)
    if not path.exists():
        return DEFAULT_DEGRADE_CEILING
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return DEFAULT_DEGRADE_CEILING
    section = data.get("acceptance")
    if not isinstance(section, dict):
        return DEFAULT_DEGRADE_CEILING
    try:
        value = int(section.get("degrade_ceiling"))
    except (TypeError, ValueError):
        return DEFAULT_DEGRADE_CEILING
    if value < 1:
        return DEFAULT_DEGRADE_CEILING
    return value


# ---------------------------------------------------------------------------
# Degrade escalation wiring: audit ledger, wg log, waived followup, notify
# ---------------------------------------------------------------------------


def _wg_dir_for(repo: Path) -> Path:
    """Same wg-dir resolution as the degrade state file."""
    wg = repo / ".wg"
    if not wg.exists():
        wg = repo / ".workgraph"
    return wg


def _audit_path(repo: Path) -> Path:
    """Append-only audit ledger: one line per escalation-worthy gate event."""
    return _wg_dir_for(repo) / "service" / "acceptance-degrade-audit.jsonl"


def _append_audit(repo: Path, event: dict[str, Any]) -> None:
    path = _audit_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({**event, "ts": dt.datetime.now(dt.timezone.utc).isoformat()})
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _escalate_degrade(
    *,
    repo: Path,
    task_id: str,
    count: int,
    ceiling: int,
    failed: int,
    total: int,
) -> None:
    """Loud escalation for one recorded degrade: audit entry + wg log.

    Best-effort by the same rule as every gate side effect: a failing
    escalation must never fail the completion path it reports on.
    """
    try:
        _append_audit(
            repo,
            {
                "event": "degraded",
                "task_id": task_id,
                "degrade_count": count,
                "ceiling": ceiling,
                "failed": failed,
                "total": total,
            },
        )
    except Exception:
        pass
    try:
        from driftdriver.cli._helpers import _wg_log_message

        _wg_log_message(
            wg_dir=_wg_dir_for(repo),
            task_id=task_id,
            message=(
                f"acceptance gate degraded (override {count}/{ceiling}): "
                f"{failed} of {total} verify commands failed"
            ),
        )
    except Exception:
        pass


def _escalate_ceiling(
    *,
    repo: Path,
    task_id: str,
    count: int,
    ceiling: int,
    failed: int,
    total: int,
) -> None:
    """Escalation for a completion attempt blocked at the ceiling: audit
    entry + wg log + waived followup (idempotent, high-signal) + wg notify
    through the configured channels. Best-effort throughout."""
    try:
        _append_audit(
            repo,
            {
                "event": "ceiling_blocked",
                "task_id": task_id,
                "degrade_count": count,
                "ceiling": ceiling,
                "failed": failed,
                "total": total,
            },
        )
    except Exception:
        pass
    try:
        from driftdriver.cli._helpers import _wg_log_message

        _wg_log_message(
            wg_dir=_wg_dir_for(repo),
            task_id=task_id,
            message=(
                f"acceptance gate blocked at degrade ceiling ({count}/{ceiling}): "
                f"{failed} of {total} verify commands still failing; completion refused"
            ),
        )
    except Exception:
        pass
    try:
        from driftdriver.drift_task_guard import guarded_add_drift_task

        waived_id = f"acceptance-waived-{task_id}"
        guarded_add_drift_task(
            wg_dir=_wg_dir_for(repo),
            task_id=waived_id,
            title=f"acceptance gate waived to the ceiling: {task_id}",
            description=(
                "The acceptance gate refused completion at the degrade ceiling.\n\n"
                f"Origin task: {task_id}\n"
                f"Degrades recorded: {count} (ceiling {ceiling})\n"
                "The task's verify commands still fail. Fix the failures, or "
                "explicitly accept the risk and reset the budget with "
                "'driftdriver acceptance reset'.\n"
            ),
            lane_tag="gate",
            after=task_id,
        )
    except Exception:
        pass
    try:
        from driftdriver.notifications import notify_wg

        notify_wg(
            task_id,
            f"acceptance gate blocked at degrade ceiling ({count}/{ceiling}) for {task_id}; "
            "waived followup filed",
            wg_dir=_wg_dir_for(repo),
        )
    except Exception:
        pass


def degrade_status(repo: Path) -> dict[str, Any]:
    """Return a summary of degrade state for CLI display."""
    state = load_degrade_state(repo)
    ceiling = _load_ceiling(repo)
    quarantined = state is None
    if state is None:
        state = {}
    return {
        "total_degraded_tasks": len(state),
        "per_task": dict(state),
        "ceiling": ceiling,
        "at_ceiling": [tid for tid, c in state.items() if c >= ceiling],
        "quarantined": quarantined,
        "note": (
            "degrade state corrupt (gate fails closed); run `driftdriver acceptance reset` after inspection"
            if quarantined
            else None
        ),
    }


# ---------------------------------------------------------------------------
# The evaluator
# ---------------------------------------------------------------------------


def evaluate_acceptance(
    task_id: str,
    verify_commands: list[str],
    repo: Path,
    *,
    degrade_ceiling: int | None = None,
    timeout: int = 120,
    record_degrade: bool = True,
    eval_root: Path | None = None,
) -> GateResult:
    """Evaluate a task's acceptance by running its verify commands.

    Each verify command is run in the repo. If all pass, the gate passes.
    If any fail, the gate blocks unless the task is under its degrade ceiling.

    The degrade ceiling defaults to the repo's drift-policy.toml
    ``[acceptance] degrade_ceiling`` (fallback ``DEFAULT_DEGRADE_CEILING``);
    an explicit ``degrade_ceiling`` argument wins over the policy file.

    Tasks with no verify commands pass with status ``no_criteria`` (the gate
    can't check what it can't run; the critic handles semantic criteria).

    ``record_degrade``: when True (completion path), a failing gate consumes a
    degrade slot. When False (inspection), the result is read-only — the gate
    reports what would happen without consuming the override.
    """
    if degrade_ceiling is None:
        degrade_ceiling = _load_ceiling(repo)
    if not verify_commands:
        return GateResult(
            status="no_criteria",
            task_id=task_id,
            reason="No verify commands in task contract; gate cannot evaluate deterministically.",
        )

    # Worktree evaluation (review D3-3): verify commands judge the
    # completing attempt's tree, which for worktree-dispatched agents is
    # their checkout, not the pre-merge main tree. Degrade state and the
    # audit ledger stay on the canonical repo - only the verify cwd moves.
    verify_cwd = Path(eval_root) if eval_root is not None else repo
    results: list[CriterionResult] = []
    for cmd in verify_commands:
        result = _run_verify(cmd, verify_cwd, timeout)
        results.append(result)

    failures = [r for r in results if not r.passed]

    if not failures:
        return GateResult(
            status="pass",
            task_id=task_id,
            results=results,
        )

    # Some commands failed — check degrade ceiling. The whole
    # read-modify-write cycle is serialized under the degrade lock so
    # concurrent completions cannot lose updates or exceed the ceiling
    # (CRIT-2).
    with _degrade_lock(repo):
        state = load_degrade_state(repo)
        if state is None:
            # CRIT-1 remediation: corrupt state fails closed.
            return GateResult(
                status="blocked",
                task_id=task_id,
                results=results,
                reason=(
                    "Degrade state is corrupt (quarantined); the gate fails closed "
                    "rather than silently restoring override budget. Run "
                    "`driftdriver acceptance reset` after inspecting the "
                    "quarantined file."
                ),
            )
        current_degrades = state.get(task_id, 0)

        if current_degrades < degrade_ceiling:
            # Under ceiling: allow with a degrade (operator override)
            if record_degrade:
                state[task_id] = current_degrades + 1
                save_degrade_state(repo, state)
                _escalate_degrade(
                    repo=repo,
                    task_id=task_id,
                    count=current_degrades + 1,
                    ceiling=degrade_ceiling,
                    failed=len(failures),
                    total=len(results),
                )
            return GateResult(
                status="degraded",
                task_id=task_id,
                results=results,
                degrade_count=current_degrades + 1,
                degrade_ceiling=degrade_ceiling,
                reason=(
                    f"{len(failures)} of {len(results)} verify commands failed. "
                    f"Degraded (override {current_degrades + 1}/{degrade_ceiling}). "
                    f"Task completes with a warning."
                ),
            )

    # At or above ceiling: hard block
    if record_degrade:
        # A genuine completion attempt refused at the ceiling escalates
        # loudly (audit, wg log, waived followup, notify); read-only
        # inspections report without escalating.
        _escalate_ceiling(
            repo=repo,
            task_id=task_id,
            count=current_degrades,
            ceiling=degrade_ceiling,
            failed=len(failures),
            total=len(results),
        )
    return GateResult(
        status="blocked",
        task_id=task_id,
        results=results,
        degrade_count=current_degrades,
        degrade_ceiling=degrade_ceiling,
        reason=(
            f"{len(failures)} of {len(results)} verify commands failed. "
            f"Degrade ceiling reached ({current_degrades}/{degrade_ceiling}). "
            f"Completion blocked. Fix the failures or reset the degrade counter."
        ),
    )


def _run_verify(command: str, repo: Path, timeout: int) -> CriterionResult:
    """Run a single verify command and return its result."""
    try:
        proc = subprocess.run(
            command,
            cwd=str(repo),
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CriterionResult(
            command=command,
            passed=proc.returncode == 0,
            exit_code=proc.returncode,
            stderr=proc.stderr.strip()[:500] if proc.stderr else "",
        )
    except subprocess.TimeoutExpired:
        return CriterionResult(
            command=command,
            passed=False,
            exit_code=None,
            stderr=f"Timed out after {timeout}s",
        )
    except Exception as exc:
        return CriterionResult(
            command=command,
            passed=False,
            exit_code=None,
            stderr=str(exc)[:500],
        )


# ---------------------------------------------------------------------------
# Task-level integration: read verify commands from a task's contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifyExtraction:
    """Typed result of extracting verify commands from a description.

    ``malformed`` is True when the description advertises verification but
    the advertised contract cannot be parsed (``error`` says why). A
    description whose verification section is explicitly absent yields
    empty ``commands`` with ``malformed`` False — that is the ``no_criteria``
    case, and the only one that may keep it.
    """

    commands: list[str]
    malformed: bool = False
    error: str = ""


_CONTRACT_OPEN_RE = re.compile(r"```wg-contract[ \t]*\r?\n")
_BARE_VERIFY_LIST_RE = re.compile(r"verify\s*=\s*\[(.*?)\]", re.DOTALL)
# A bare verify declaration only counts at the start of a line (with
# optional indentation): mid-sentence prose ("set verify = true in config")
# and prefixed words ("reverify = x") are not declarations.
_BARE_VERIFY_KEY_RE = re.compile(r"^[ \t]*verify[ \t]*=", re.MULTILINE)


@dataclass(frozen=True)
class ContractFence:
    """One ``wg-contract`` fence: its span and its decoded TOML table.

    ``start``/``end`` span the full fence — opening backticks through the
    closing fence — so callers can strip fenced regions when scanning the
    prose outside contracts.
    """

    start: int
    end: int
    body: str
    table: dict[str, Any]


def parse_contract_fences(description: str) -> tuple[list[ContractFence], str | None]:
    """Parse every ``wg-contract`` fence in a description, fail-closed.

    This is the ONE shared fence parser for plan preflight and the
    acceptance gate, with one documented semantic:

    - Every ``wg-contract`` fence is authoritative. All of them are parsed,
      in order of appearance; there is no "first fence wins" reading.
    - A fence that is unclosed, is malformed TOML, or does not decode to a
      table is an error for the whole description — an advertised contract
      must be parseable for its verification to count.
    - ``verify``, when declared in a fence, must be a list of strings (see
      :func:`verify_from_table`). Command lists declared across multiple
      fences must agree; callers decide what ``agree`` means for them
      (the gate requires equality across every declaration, preflight
      requires equality with the node's explicit ``verify`` field).
    """
    fences: list[ContractFence] = []
    pos = 0
    while True:
        opening = _CONTRACT_OPEN_RE.search(description, pos)
        if opening is None:
            return fences, None
        closing = description.find("```", opening.end())
        if closing < 0:
            return fences, "wg-contract fence is missing a closing fence"
        body = description[opening.end() : closing]
        try:
            table = tomllib.loads(body)
        except (tomllib.TOMLDecodeError, TypeError, ValueError) as exc:
            return fences, f"wg-contract TOML is malformed: {exc}"
        if not isinstance(table, dict):
            return fences, "wg-contract TOML must decode to a table"
        fences.append(ContractFence(opening.start(), closing + 3, body, table))
        pos = closing + 3


def verify_from_table(table: dict[str, Any]) -> list[str] | None | str:
    """Read ``verify`` from a parsed contract table.

    Returns the filtered command list, ``None`` when the table declares no
    ``verify`` key, or an error string when the advertised value is not a
    list of strings.
    """
    if "verify" not in table:
        return None
    value = table["verify"]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return 'wg-contract verify must be a list of quoted commands'
    return [command for command in value if command.strip()]


def _extract_verify_commands(description: str) -> VerifyExtraction:
    """Extract the verify command list from a task's contract, fail-closed.

    Every ``wg-contract`` fence in the description is parsed as TOML via the
    shared fence parser (materialized tasks carry an LLM-authored contract
    fence plus the canonical ``## Validation`` fence). Legacy fence-less
    ``verify = [...]`` declarations keep working. A description that
    advertises verification anywhere but cannot be parsed is malformed — it
    must block completion rather than silently degrade to ``no_criteria``.
    """
    fences, fence_error = parse_contract_fences(description)
    if fence_error:
        return VerifyExtraction([], True, fence_error)

    declared: list[list[str]] = []
    for fence in fences:
        commands = verify_from_table(fence.table)
        if isinstance(commands, str):
            return VerifyExtraction([], True, commands)
        if commands:
            declared.append(commands)

    # Legacy fence-less declarations: same fail-closed rule outside fences.
    remainder = ""
    prev = 0
    for fence in fences:
        remainder += description[prev:fence.start]
        prev = fence.end
    remainder += description[prev:]

    bracket = _BARE_VERIFY_LIST_RE.search(remainder)
    if bracket is not None:
        raw = bracket.group(1).strip()
        if raw:
            try:
                value = tomllib.loads(f"verify = [{raw}]")["verify"]
            except (KeyError, tomllib.TOMLDecodeError, TypeError, ValueError) as exc:
                return VerifyExtraction([], True, f"verify declaration is malformed: {exc}")
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                return VerifyExtraction([], True, "verify must be a list of quoted commands")
            commands = [command for command in value if command.strip()]
            if commands:
                declared.append(commands)
    elif _BARE_VERIFY_KEY_RE.search(remainder):
        return VerifyExtraction(
            [], True, 'verify is advertised but is not a list: expected verify = ["command"]'
        )

    if not declared:
        # Verification section explicitly absent (or declared empty).
        return VerifyExtraction([])
    first, *rest = declared
    for other in rest:
        if other != first:
            return VerifyExtraction(
                [],
                True,
                f"contradictory verify declarations: {first} vs {other}",
            )
    return VerifyExtraction(first)


def _snapshot_dir(wg_dir: Path) -> Path:
    return wg_dir / "verify-snapshots"


def _read_task_description(graph_path: Path, task_id: str) -> str | None:
    """Read one task description from graph.jsonl, or None when absent."""
    if not graph_path.exists():
        return None
    try:
        for line in graph_path.read_text().splitlines():
            if not line.strip():
                continue
            task = json.loads(line)
            if task.get("id") == task_id:
                return str(task.get("description", ""))
    except (json.JSONDecodeError, OSError):
        pass
    return None


def snapshot_verify(wg_dir: Path, task_id: str) -> dict[str, Any] | None:
    """Pin a task verify-command list at claim time (snapshot at claim).

    Called when a task is claimed; each claim re-pins the contract as it
    stands at that claim. The gate later runs the snapshotted commands, so
    a contract mutated mid-flight cannot change what completion is judged
    against - the attempt is judged by the contract it began under.
    Returns the payload written, or None when the graph is unreadable
    (fail closed: no pin, the gate falls back to the live contract).
    """
    description = _read_task_description(wg_dir / "graph.jsonl", task_id)
    if description is None:
        return None
    from datetime import datetime, timezone

    payload: dict[str, Any] = {
        "task_id": task_id,
        "snapshot_at": datetime.now(timezone.utc).isoformat(),
    }
    extraction = _extract_verify_commands(description)
    if extraction.malformed:
        payload["malformed"] = True
        payload["error"] = extraction.error
    else:
        payload["commands"] = extraction.commands
    directory = _snapshot_dir(wg_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{task_id}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return payload


def _load_snapshot(wg_dir: Path, task_id: str) -> dict[str, Any] | None:
    path = _snapshot_dir(wg_dir) / f"{task_id}.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return payload if isinstance(payload, dict) else None


def check_task(
    wg_dir: Path,
    task_id: str,
    *,
    record_degrade: bool = True,
    eval_root: Path | None = None,
) -> GateResult:
    """Read a task's verify commands from graph.jsonl and run the acceptance gate.

    This is the integration point: the coordinator (or speedrift post-task
    check) calls this before accepting a task's completion. It reads the
    task's contract from the graph, extracts the verify commands, and runs
    the deterministic gate.

    Tasks without verify commands pass with ``no_criteria`` — the gate can't
    check what it can't run, and semantic criteria are the critic's job.
    A contract that advertises verification but cannot be parsed returns
    ``malformed_contract`` and blocks completion: fail closed, no degrade.
    """
    repo = wg_dir.parent if wg_dir.name in (".workgraph", ".wg") else wg_dir
    graph_path = wg_dir / "graph.jsonl"

    if not graph_path.exists():
        return GateResult(
            status="no_criteria",
            task_id=task_id,
            reason=f"graph.jsonl not found at {graph_path}",
        )

    description = _read_task_description(graph_path, task_id) or ""

    snapshot = _load_snapshot(wg_dir, task_id)
    if snapshot is not None and snapshot.get("malformed"):
        # The claim-time contract was already unparseable: the pin itself
        # blocks. A live fix cannot un-pin a malformed claim.
        return GateResult(
            status="malformed_contract",
            task_id=task_id,
            reason=(
                "Task contract was malformed when the task was claimed "
                f"(snapshot: {snapshot.get('error')}). Completion blocked - "
                "re-claim under a parseable contract."
            ),
        )

    extraction = _extract_verify_commands(description)
    if snapshot is not None:
        # Snapshot at claim: the attempt is judged by the contract it
        # began under. The gate runs the snapshotted commands; a live
        # contract that has since changed is recorded as drift.
        commands = [str(c) for c in snapshot.get("commands", [])]
        drift = not extraction.malformed and extraction.commands != commands
        result = evaluate_acceptance(
            task_id, commands, repo, record_degrade=record_degrade, eval_root=eval_root
        )
        if drift:
            result.contract_drift = True
            result.reason = (
                result.reason
                + (" " if result.reason else "")
                + "Note: the wg-contract verify entry changed after claim; "
                "the gate ran the commands pinned at claim time."
            ).strip()
        return result

    if extraction.malformed:
        # Fail closed: an advertised-but-unparseable contract blocks
        # completion outright. It is not a degrade-able verify failure —
        # the override budget exists for failing commands, not for
        # contracts the gate cannot even read.
        return GateResult(
            status="malformed_contract",
            task_id=task_id,
            reason=(
                "Task contract advertises verification but it cannot be parsed: "
                f"{extraction.error}. Completion blocked — fix the wg-contract "
                "verify entry."
            ),
        )
    return evaluate_acceptance(
        task_id, extraction.commands, repo, record_degrade=record_degrade, eval_root=eval_root
    )


# ---------------------------------------------------------------------------
# Contract-facing API: typed AcceptanceEvaluator + per-repo DegradeCounter
# ---------------------------------------------------------------------------
# Additive layer for the accept-evaluator-core contract: the per-task
# machinery above (verify-command gates, per-task degrade state with
# quarantine) stays untouched and authoritative; these names add the typed
# structural evaluator and the per-repo hard-lock counter the contract
# specifies. The two degrade systems are distinct on purpose: per-task
# (service state, quarantine, ceiling 3 fallback) vs per-repo (this layer,
# ceiling 5 fallback).

#: Fallback ceiling for the per-repo DegradeCounter (contract default).
DEFAULT_REPO_DEGRADE_CEILING = 5

_REPO_STATE_REL = Path(".workgraph") / "acceptance_degrade_state.json"
_REPO_CEILING_KEY = "repo_degrade_ceiling"


class AcceptanceEvaluator:
    """Deterministic evaluator over typed structural acceptance criteria.

    Accepts a list of acceptance_criteria dicts and a dict of artifacts and
    returns the structured GateResult. Four structural check types are
    implemented: file_exists, pattern_match, command_exit_code,
    checkbox_state. Empty or missing criteria return the passthrough
    no_criteria result, which never blocks completion. Pure until
    evaluate() is invoked; the only side effect is a timeout-bounded
    subprocess for command_exit_code criteria.
    """

    def __init__(
        self,
        root: Path | str = ".",
        *,
        task_id: str = "acceptance-evaluator",
        timeout: int = 120,
    ) -> None:
        self._root = Path(root)
        self._task_id = task_id
        self._timeout = timeout

    def evaluate(
        self,
        acceptance_criteria: list[dict[str, Any]] | None,
        artifacts: dict[str, Any] | None = None,
    ) -> GateResult:
        criteria = list(acceptance_criteria or [])
        if not criteria:
            return GateResult(
                status="no_criteria",
                task_id=self._task_id,
                reason="No acceptance criteria declared; passthrough.",
            )
        results = [self._run_check(c, artifacts or {}) for c in criteria]
        passed = all(r.passed for r in results)
        return GateResult(
            status="pass" if passed else "blocked",
            task_id=self._task_id,
            results=results,
        )

    def _run_check(
        self, criterion: dict[str, Any], artifacts: dict[str, Any]
    ) -> CriterionResult:
        kind = str(criterion.get("type") or "").strip()
        handlers = {
            "file_exists": self._check_file_exists,
            "pattern_match": self._check_pattern_match,
            "command_exit_code": self._check_command_exit_code,
            "checkbox_state": self._check_checkbox_state,
        }
        handler = handlers.get(kind)
        if handler is None:
            return CriterionResult(command=repr(criterion), passed=False)
        try:
            return handler(criterion, artifacts)
        except Exception:
            return CriterionResult(command=repr(criterion), passed=False)

    def _resolve_path(
        self, criterion: dict[str, Any], artifacts: dict[str, Any]
    ) -> Path | None:
        if criterion.get("artifact") is not None:
            value = artifacts.get(str(criterion["artifact"]))
            if value is None:
                return None
            return self._root / str(value)
        if criterion.get("path") is None:
            return None
        return self._root / str(criterion["path"])

    def _check_file_exists(
        self, criterion: dict[str, Any], artifacts: dict[str, Any]
    ) -> CriterionResult:
        path = self._resolve_path(criterion, artifacts)
        ok = path is not None and path.exists()
        return CriterionResult(
            command="file_exists: " + str(path),
            passed=ok,
        )

    def _check_pattern_match(
        self, criterion: dict[str, Any], artifacts: dict[str, Any]
    ) -> CriterionResult:
        path = self._resolve_path(criterion, artifacts)
        pattern = str(criterion.get("pattern") or "")
        if path is None or not pattern or not path.exists():
            return CriterionResult(
                command="pattern_match: " + pattern,
                passed=False,
            )
        found = re.search(pattern, path.read_text(encoding="utf-8", errors="replace")) is not None
        return CriterionResult(command="pattern_match: " + pattern, passed=found)

    def _check_command_exit_code(
        self, criterion: dict[str, Any], artifacts: dict[str, Any]
    ) -> CriterionResult:
        command = str(criterion.get("command") or "").strip()
        expected = int(criterion.get("expected_exit", 0))
        if not command:
            return CriterionResult(command="command_exit_code: (none)", passed=False)
        try:
            proc = subprocess.run(
                command, shell=True, cwd=str(self._root), capture_output=True, timeout=self._timeout
            )
        except subprocess.TimeoutExpired:
            return CriterionResult(command=command, passed=False)
        return CriterionResult(command=command, passed=proc.returncode == expected, exit_code=proc.returncode)

    def _check_checkbox_state(
        self, criterion: dict[str, Any], artifacts: dict[str, Any]
    ) -> CriterionResult:
        path = self._resolve_path(criterion, artifacts)
        label = str(criterion.get("label") or "").strip()
        expected = bool(criterion.get("expected", True))
        if path is None or not label or not path.exists():
            return CriterionResult(command="checkbox_state: " + label, passed=False)
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if label not in line:
                continue
            stripped = line.strip()
            checked = (
                stripped.startswith("- [x]")
                or stripped.startswith("- [X]")
                or stripped.startswith("* [x]")
            )
            return CriterionResult(command="checkbox_state: " + label, passed=checked == expected)
        return CriterionResult(command="checkbox_state: " + label, passed=False)


class DegradeCounter:
    """Per-repo degrade counter with a hard lock at the ceiling.

    Persists its count to .workgraph/acceptance_degrade_state.json (atomic
    tmp+replace; corrupt state fails open to 0) so the count survives process
    restarts. The ceiling loads from the repo drift policy (the
    repo_degrade_ceiling key in the acceptance section), falling back to the
    default 5 when the file or key is absent. Once the count reaches the
    ceiling, is_hard_locked() returns True and further degrade() calls return
    a locked result without incrementing. reset() clears count and lock.
    Distinct from the per-task degrade machinery above by design.
    """

    def __init__(self, repo_root: Path | str = ".") -> None:
        self._root = Path(repo_root)

    def _state_path(self) -> Path:
        return self._root / _REPO_STATE_REL

    def _load(self) -> int:
        path = self._state_path()
        if not path.exists():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return int(data.get("count", 0) or 0)
        except Exception:
            return 0

    def _save(self, count: int) -> None:
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"count": int(count)}), encoding="utf-8")
        tmp.replace(path)

    def ceiling(self) -> int:
        """Ceiling from the repo drift policy, default 5 when absent."""
        path = _policy_path(self._root)
        if not path.exists():
            return DEFAULT_REPO_DEGRADE_CEILING
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return DEFAULT_REPO_DEGRADE_CEILING
        section = data.get("acceptance")
        if not isinstance(section, dict):
            return DEFAULT_REPO_DEGRADE_CEILING
        try:
            value = int(section.get(_REPO_CEILING_KEY))
        except (TypeError, ValueError):
            return DEFAULT_REPO_DEGRADE_CEILING
        return value if value > 0 else DEFAULT_REPO_DEGRADE_CEILING

    def count(self) -> int:
        return self._load()

    def degrade(self) -> dict[str, Any]:
        """Increment once; at/over the ceiling return a locked result
        without incrementing further."""
        if self.is_hard_locked():
            return {"count": self.count(), "locked": True, "incremented": False}
        new_count = self.count() + 1
        try:
            self._save(new_count)
        except Exception:
            pass
        return {"count": new_count, "locked": new_count >= self.ceiling(), "incremented": True}

    def is_hard_locked(self) -> bool:
        return self.count() >= self.ceiling()

    def reset(self) -> None:
        try:
            self._state_path().unlink(missing_ok=True)
        except Exception:
            pass