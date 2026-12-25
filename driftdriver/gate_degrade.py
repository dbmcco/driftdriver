"""Per-repo gate-degrade ledger and ceiling.

The escape hatch in cli/check.py degrades a blocking gate to advisory so
--after dependents unblock; that exit-code contract is untouchable
(deadlock-safety). What can accumulate silently is the degrades themselves
across tasks. This module counts them per repo and answers one question:
has the ceiling been crossed? The ceiling bounds AUTONOMY, not the exit
code: at/over the ceiling the caller escalates (loud notify,
high-priority followup, speedrift flipped to observe so autonomous dispatch
halts) instead of silently waiving more drift.

Ledger integrity is best-effort and fail-open, mirroring the per-task
counter: a corrupt or unreadable ledger reads as 0 rather than raising,
because the ledger must never itself deadlock the gate.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: Ceiling default and fallback when config is missing or malformed.
DEFAULT_REPO_DEGRADE_CEILING = 5

_LEDGER_NAME = "gate-repo-degrade-ledger.json"
_CONFIG_FIELD = "gate_repo_degrade_ceiling"


def _ledger_path(wg_dir: Path) -> Path:
    return Path(wg_dir) / _LEDGER_NAME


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


def read_repo_degrades(wg_dir: Path) -> int:
    """Read the repo-wide degrade count, failing open (0) on any error."""
    path = _ledger_path(Path(wg_dir))
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return int(data.get("degrades", 0))
    except Exception:
        return 0


def write_repo_degrade_ledger(wg_dir: Path, count: int) -> None:
    """Atomically persist the repo-wide degrade count."""
    path = _ledger_path(Path(wg_dir))
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"degrades": int(count)}, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def record_repo_degrade(
    wg_dir: Path, task_id: str | None, *, ceiling: int
) -> dict[str, Any]:
    """Increment the per-repo ledger for one degrade.

    Returns {"count": n, "crossed": n >= ceiling} so the caller can decide to
    escalate without a second read. The increment itself is the ledger's only
    write path; nothing here touches the gate exit code.
    """
    count = read_repo_degrades(wg_dir) + 1
    try:
        path = _ledger_path(Path(wg_dir))
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "degrades": count,
                    "ceiling": int(ceiling),
                    "last_task_id": str(task_id or ""),
                    "updated_at": datetime.now(UTC).isoformat(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:
        pass  # ledger integrity is best-effort; the gate decision stands
    return {"count": count, "crossed": count >= int(ceiling)}


def reset_repo_degrades(wg_dir: Path) -> None:
    """Clear the repo ledger. Called when the waived drift has been addressed
    and the operator re-arms the ceiling; fail-safe like the per-task reset."""
    try:
        _ledger_path(Path(wg_dir)).unlink(missing_ok=True)
    except Exception:
        pass
