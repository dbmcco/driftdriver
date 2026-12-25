"""Per-repo degrade ceiling: bounds autonomy, never the exit code.

The escape hatch must always degrade the gate exit to advisory so --after
dependents unblock (deadlock-safety). The repo ledger counts every degrade
across tasks; at/over the ceiling the degrade still fires but escalates:
loud log + high-priority ceiling followup + speedrift flipped to observe
(autonomous dispatch halts). Under the ceiling, degrades accumulate quietly.
"""
from __future__ import annotations

from driftdriver.cli.check import ExitCode, _apply_gate_with_escape, _read_gate_failures
from driftdriver.gate_degrade import (
    DEFAULT_REPO_DEGRADE_CEILING,
    load_repo_degrade_ceiling,
    read_repo_degrades,
    reset_repo_degrades,
    write_repo_degrade_ledger,
)


def _patch_side_effects(monkeypatch):
    """Record degrade/escalation side effects instead of hitting wg."""
    calls = {"log": [], "waived": [], "ceiling": [], "mode": []}
    monkeypatch.setattr(
        "driftdriver.cli.check._wg_log_message",
        lambda **kw: calls["log"].append(kw),
    )
    monkeypatch.setattr(
        "driftdriver.cli.check._ensure_gate_waived_followup",
        lambda **kw: calls["waived"].append(kw),
    )
    monkeypatch.setattr(
        "driftdriver.cli.check._ensure_gate_ceiling_followup",
        lambda **kw: calls["ceiling"].append(kw) or "gate-degrade-ceiling",
    )
    monkeypatch.setattr(
        "driftdriver.cli.check._flip_speedrift_to_observe",
        lambda **kw: calls["mode"].append(kw),
    )
    return calls


def _degrade(tmp_path, task_id, *, max_failures=1):
    return _apply_gate_with_escape(
        wg_dir=tmp_path,
        task_id=task_id,
        blocks=True,
        blocking_count=1,
        max_failures=max_failures,
    )


def test_under_ceiling_degrades_normally_and_increments(tmp_path, monkeypatch):
    calls = _patch_side_effects(monkeypatch)
    result = _degrade(tmp_path, "task-A")
    assert result["exit_code"] == ExitCode.ok
    assert result["degraded"] is True
    assert result["repo_degrades"] == 1
    assert result["escalated"] is False
    assert read_repo_degrades(tmp_path) == 1
    assert calls["mode"] == []
    assert calls["ceiling"] == []


def test_threshold_crossing_escalates_but_still_degrades(tmp_path, monkeypatch):
    calls = _patch_side_effects(monkeypatch)
    write_repo_degrade_ledger(tmp_path, DEFAULT_REPO_DEGRADE_CEILING - 1)
    result = _degrade(tmp_path, "task-B")
    assert result["exit_code"] == ExitCode.ok
    assert result["degraded"] is True
    assert result["repo_degrades"] == DEFAULT_REPO_DEGRADE_CEILING
    assert result["escalated"] is True
    assert len(calls["mode"]) == 1
    assert len(calls["ceiling"]) == 1
    assert calls["ceiling"][0]["degrades"] == DEFAULT_REPO_DEGRADE_CEILING
    assert calls["ceiling"][0]["task_id"] == "task-B"
    assert any("ceiling" in c["message"].lower() for c in calls["log"])


def test_over_ceiling_keeps_degrading_and_escalating(tmp_path, monkeypatch):
    calls = _patch_side_effects(monkeypatch)
    write_repo_degrade_ledger(tmp_path, DEFAULT_REPO_DEGRADE_CEILING)
    result = _degrade(tmp_path, "task-C")
    assert result["exit_code"] == ExitCode.ok
    assert result["degraded"] is True
    assert result["repo_degrades"] == DEFAULT_REPO_DEGRADE_CEILING + 1
    assert result["escalated"] is True


def test_reset_clears_the_ledger(tmp_path, monkeypatch):
    _patch_side_effects(monkeypatch)
    _degrade(tmp_path, "task-D")
    reset_repo_degrades(tmp_path)
    assert read_repo_degrades(tmp_path) == 0
    result = _degrade(tmp_path, "task-D")
    assert result["repo_degrades"] == 1
    assert result["escalated"] is False


def test_gate_pass_leaves_ledger_untouched(tmp_path, monkeypatch):
    _patch_side_effects(monkeypatch)
    _degrade(tmp_path, "task-E")
    passed = _apply_gate_with_escape(
        wg_dir=tmp_path,
        task_id="task-E",
        blocks=False,
        blocking_count=0,
        max_failures=1,
    )
    assert passed["exit_code"] == ExitCode.ok
    assert read_repo_degrades(tmp_path) == 1
    assert _read_gate_failures(tmp_path, "task-E") == 0


def test_task_failure_below_threshold_does_not_increment_ledger(tmp_path, monkeypatch):
    _patch_side_effects(monkeypatch)
    result = _degrade(tmp_path, "task-F", max_failures=3)
    assert result["exit_code"] == ExitCode.findings
    assert result["degraded"] is False
    assert read_repo_degrades(tmp_path) == 0


def test_ceiling_falls_back_to_default_on_bad_config(tmp_path, monkeypatch):
    class _BadPolicy:
        enforcement = {"gate_repo_degrade_ceiling": "not-a-number"}

    monkeypatch.setattr(
        "driftdriver.policy.load_drift_policy",
        lambda wg_dir: _BadPolicy(),
    )
    assert load_repo_degrade_ceiling(tmp_path) == DEFAULT_REPO_DEGRADE_CEILING
