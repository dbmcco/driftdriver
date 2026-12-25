"""Per-repo gate-degrade ledger: pure storage with fail-open semantics.

Mirrors the per-task gate-failure counter in cli/check.py: atomic
(tmp+replace) writes, best-effort integrity (a corrupt or unreadable ledger
fails open to count 0 and never raises, because the ledger must never itself
deadlock the gate). Stored at wg_dir/.gate-failures/_repo.json with the
shape {count, last_degraded_task, last_degraded_at, circuit_broken}.

This module is storage and accessors only. The ceiling logic in cli/check.py
consumes it: every degrade increments the repo-wide count, and at/over the
configured ceiling the caller escalates (loud notify, high-priority followup,
speedrift flipped to observe) instead of silently waiving more drift — while
the gate exit code stays advisory so --after dependents always unblock.

The ceiling-facing helpers (read_repo_degrades, write_repo_degrade_ledger,
record_repo_degrade, reset_repo_degrades) are thin aliases over the contract
functions, kept so the ceiling wiring and its tests read at a glance.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: Ceiling default and fallback when config is missing or malformed.
DEFAULT_REPO_DEGRADE_CEILING = 5

_LEDGER_DIR_NAME = ".gate-failures"
_LEDGER_FILE_NAME = "_repo.json"
_CONFIG_FIELD = "gate_repo_degrade_ceiling"


def _ledger_path(wg_dir: Path) -> Path:
    return Path(wg_dir) / _LEDGER_DIR_NAME / _LEDGER_FILE_NAME


def _empty_state() -> dict[str, Any]:
    return {
        "count": 0,
        "last_degraded_task": "",
        "last_degraded_at": "",
        "circuit_broken": False,
    }


def read_repo_degrade(wg_dir: Path) -> dict[str, Any]:
    """Read the ledger state, failing open to the empty state on any error."""
    path = _ledger_path(Path(wg_dir))
    if not path.exists():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return _empty_state()
        state = _empty_state()
        state["count"] = int(data.get("count", 0) or 0)
        state["last_degraded_task"] = str(data.get("last_degraded_task", "") or "")
        state["last_degraded_at"] = str(data.get("last_degraded_at", "") or "")
        state["circuit_broken"] = bool(data.get("circuit_broken", False))
        return state
    except Exception:
        return _empty_state()


def _write_ledger_state(wg_dir: Path, state: dict[str, Any]) -> None:
    """Atomically persist the ledger (tmp+replace), never raising."""
    path = _ledger_path(Path(wg_dir))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def increment_repo_degrade(wg_dir: Path, task_id: str | None) -> dict[str, Any]:
    """Increment the repo-wide degrade count for one degrade.

    Returns the new state (the in-memory answer stands even if the persist
    is best-effort and fails); the ledger write must never raise into the
    gate path.
    """
    state = read_repo_degrade(wg_dir)
    state["count"] = int(state.get("count", 0)) + 1
    state["last_degraded_task"] = str(task_id or "")
    state["last_degraded_at"] = datetime.now(UTC).isoformat()
    try:
        _write_ledger_state(wg_dir, state)
    except Exception:
        pass  # ledger integrity is best-effort; the gate decision stands
    return state


def reset_repo_degrade(wg_dir: Path) -> None:
    """Clear the ledger (operator re-arms after addressing the waived drift)."""
    try:
        _ledger_path(Path(wg_dir)).unlink(missing_ok=True)
    except Exception:
        pass


def load_repo_degrade_ceiling(wg_dir: Path) -> int:
    """Read the ceiling from the enforcement policy's gate_repo_degrade_ceiling
    key, falling back to the default on any error, missing key, or a value
    that is not a positive integer."""
    try:
        from driftdriver.policy import load_drift_policy

        policy = load_drift_policy(Path(wg_dir))
        raw = dict(getattr(policy, "enforcement", {}) or {}).get(_CONFIG_FIELD)
    except Exception:
        return DEFAULT_REPO_DEGRADE_CEILING
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_REPO_DEGRADE_CEILING
    return value if value > 0 else DEFAULT_REPO_DEGRADE_CEILING


# ---------------------------------------------------------------------------
# Ceiling-facing aliases (consumed by cli/check.py and its tests)
# ---------------------------------------------------------------------------


def read_repo_degrades(wg_dir: Path) -> int:
    return int(read_repo_degrade(wg_dir)["count"])


def write_repo_degrade_ledger(wg_dir: Path, count: int) -> None:
    """Seed the ledger count directly (test/setup seam)."""
    state = _empty_state()
    state["count"] = int(count)
    _write_ledger_state(wg_dir, state)


def record_repo_degrade(
    wg_dir: Path, task_id: str | None, *, ceiling: int
) -> dict[str, Any]:
    """Record one degrade and answer whether the ceiling is crossed."""
    state = increment_repo_degrade(wg_dir, task_id)
    return {"count": state["count"], "crossed": state["count"] >= int(ceiling)}


def reset_repo_degrades(wg_dir: Path) -> None:
    reset_repo_degrade(wg_dir)
