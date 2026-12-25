"""Per-repo degrade ledger: pure storage with fail-open semantics.

Mirrors the per-task gate-failure counter: atomic tmp+replace writes,
best-effort integrity (corrupt state fails open to count 0, never raises),
stored at wg_dir/.gate-failures/_repo.json. The ceiling logic in
cli/check.py consumes this module; nothing here enforces anything.
"""
from __future__ import annotations

import json
import threading

from driftdriver.gate_degrade import (
    increment_repo_degrade,
    read_repo_degrade,
    reset_repo_degrade,
)


def test_read_missing_file_fails_open_to_zero(tmp_path):
    state = read_repo_degrade(tmp_path)
    assert state["count"] == 0


def test_read_corrupt_file_fails_open_to_zero(tmp_path):
    ledger = tmp_path / ".gate-failures" / "_repo.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("{not json", encoding="utf-8")
    state = read_repo_degrade(tmp_path)
    assert state["count"] == 0


def test_increment_persists_and_records_task_and_time(tmp_path):
    first = increment_repo_degrade(tmp_path, "task-A")
    assert first["count"] == 1
    assert first["last_degraded_task"] == "task-A"
    assert first["last_degraded_at"]
    second = increment_repo_degrade(tmp_path, "task-B")
    assert second["count"] == 2
    assert second["last_degraded_task"] == "task-B"
    reread = read_repo_degrade(tmp_path)
    assert reread["count"] == 2
    assert reread["last_degraded_task"] == "task-B"


def test_ledger_lives_at_contract_path_with_contract_shape(tmp_path):
    increment_repo_degrade(tmp_path, "task-C")
    ledger = tmp_path / ".gate-failures" / "_repo.json"
    assert ledger.exists()
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert set(data) >= {"count", "last_degraded_task", "last_degraded_at", "circuit_broken"}


def test_reset_clears_the_ledger(tmp_path):
    increment_repo_degrade(tmp_path, "task-D")
    increment_repo_degrade(tmp_path, "task-D")
    reset_repo_degrade(tmp_path)
    assert read_repo_degrade(tmp_path)["count"] == 0
    assert not (tmp_path / ".gate-failures" / "_repo.json").exists()


def test_reset_is_safe_when_nothing_recorded(tmp_path):
    reset_repo_degrade(tmp_path)  # must not raise
    assert read_repo_degrade(tmp_path)["count"] == 0


def test_concurrent_increments_never_corrupt_the_ledger(tmp_path):
    threads = []
    for i in range(8):
        t = threading.Thread(
            target=increment_repo_degrade,
            args=(tmp_path, "task-T%d" % i),
        )
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    state = read_repo_degrade(tmp_path)
    assert isinstance(state["count"], int)
    assert 1 <= state["count"] <= 8
    ledger = tmp_path / ".gate-failures" / "_repo.json"
    json.loads(ledger.read_text(encoding="utf-8"))  # never torn or corrupt


def test_increment_survives_an_unwritable_ledger_without_raising(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(
        "driftdriver.gate_degrade._write_ledger_state",
        boom,
    )
    state = increment_repo_degrade(tmp_path, "task-E")
    assert state["count"] == 1  # in-memory answer stands; ledger is best-effort
