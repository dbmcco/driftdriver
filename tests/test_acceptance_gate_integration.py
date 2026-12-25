# ABOUTME: Integration tests for the acceptance gate on the completion path.
# ABOUTME: Exercises check_task against a real (temp) workgraph: blocking,
# ABOUTME: degrade flow, ceiling trip, and reset — as the coordinator sees it.

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from driftdriver.acceptance_gate import (
    check_task,
    degrade_status,
    load_degrade_state,
    reset_degrade,
)

TASK_BLOCKING = "integration.blocking"
TASK_DEGRADE = "integration.degrade"


def _make_workgraph(tmp: str) -> Path:
    """Create a minimal .workgraph with two tasks carrying verify commands."""
    wg_dir = Path(tmp) / ".workgraph"
    wg_dir.mkdir(parents=True, exist_ok=True)
    tasks = [
        {
            "kind": "task",
            "id": TASK_BLOCKING,
            "title": "Blocking task",
            "description": (
                "```wg-contract\n"
                'verify = ["false", "true"]\n'
                "```\n"
            ),
        },
        {
            "kind": "task",
            "id": TASK_DEGRADE,
            "title": "Degrade task",
            "description": (
                "```wg-contract\n"
                'verify = ["exit 1"]\n'
                "```\n"
            ),
        },
        {
            "kind": "task",
            "id": "integration.nocriteria",
            "title": "No criteria task",
            "description": "Just a plain description, no contract fence.",
        },
    ]
    with open(wg_dir / "graph.jsonl", "w") as fh:
        for task in tasks:
            fh.write(json.dumps(task) + "\n")
    return wg_dir


class TestCompletionPathBlocking(unittest.TestCase):
    """A task with failing verify commands cannot complete."""

    def test_failing_verify_commands_report_each_criterion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            result = check_task(wg_dir, TASK_BLOCKING, record_degrade=True)
        self.assertEqual(result.total_count, 2)
        self.assertEqual(result.passed_count, 1)
        statuses = {r.command: r.passed for r in result.results}
        self.assertFalse(statuses["false"])
        self.assertTrue(statuses["true"])

    def test_gate_blocks_after_ceiling_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            # Consume the degrade budget through completion attempts.
            for _ in range(3):
                result = check_task(wg_dir, TASK_BLOCKING, record_degrade=True)
                self.assertEqual(result.status, "degraded")
            # The next completion attempt is hard-blocked.
            result = check_task(wg_dir, TASK_BLOCKING, record_degrade=True)
        self.assertEqual(result.status, "blocked")
        self.assertTrue(result.is_blocking)
        self.assertIn("ceiling reached", result.reason)

    def test_read_only_check_does_not_consume_degrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            # Inspection (record_degrade=False) must not consume the budget.
            for _ in range(5):
                result = check_task(wg_dir, TASK_BLOCKING, record_degrade=False)
            self.assertEqual(result.status, "degraded")
            state = load_degrade_state(Path(tmp))
        self.assertEqual(state.get(TASK_BLOCKING, 0), 0)


class TestDegradeFlow(unittest.TestCase):
    """The escape hatch completes the task once, then blocks at the ceiling."""

    def test_degrade_increments_counter_and_reports_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            result = check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            state = load_degrade_state(Path(tmp))
        self.assertEqual(result.status, "degraded")
        self.assertFalse(result.is_blocking)
        self.assertEqual(result.degrade_count, 1)
        self.assertIn("override 1/3", result.reason)
        self.assertIn("Task completes with a warning", result.reason)
        self.assertEqual(state.get(TASK_DEGRADE), 1)

    def test_beyond_ceiling_blocked_without_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            for _ in range(3):
                check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            result = check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
        self.assertEqual(result.status, "blocked")
        self.assertTrue(result.is_blocking)
        self.assertEqual(result.degrade_count, 3)

    def test_reset_restores_degrade_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            for _ in range(3):
                check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            self.assertEqual(
                check_task(wg_dir, TASK_DEGRADE, record_degrade=True).status,
                "blocked",
            )
            cleared = reset_degrade(Path(tmp), task_id=TASK_DEGRADE)
            result = check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
        self.assertEqual(cleared, 1)
        self.assertEqual(result.status, "degraded")
        self.assertEqual(result.degrade_count, 1)

    def test_degrade_status_reflects_counter_and_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            status = degrade_status(Path(tmp))
        self.assertEqual(status["per_task"][TASK_DEGRADE], 1)
        self.assertEqual(status["ceiling"], 3)

    def test_task_without_criteria_passes_through(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            result = check_task(wg_dir, "integration.nocriteria", record_degrade=True)
        self.assertEqual(result.status, "no_criteria")
        self.assertFalse(result.is_blocking)

    def test_check_task_uses_policy_ceiling(self) -> None:
        """The wired completion path honors drift-policy.toml [acceptance]."""
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            (wg_dir / "drift-policy.toml").write_text(
                "[acceptance]\ndegrade_ceiling = 1\n", encoding="utf-8"
            )
            first = check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            second = check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
        self.assertEqual(first.status, "degraded")
        self.assertEqual(first.degrade_ceiling, 1)
        self.assertEqual(second.status, "blocked")
        self.assertIn("ceiling reached", second.reason)


class TestMalformedContractCompletion(unittest.TestCase):
    """A contract that advertises verification but cannot be parsed blocks
    completion hard — it never degrades and never reports no_criteria."""

    def _gate(self, tmp: str, task_id: str, description: str) -> object:
        wg_dir = Path(tmp) / ".workgraph"
        wg_dir.mkdir(parents=True, exist_ok=True)
        task = {"kind": "task", "id": task_id, "title": task_id, "description": description}
        with open(wg_dir / "graph.jsonl", "a") as fh:
            fh.write(json.dumps(task) + "\n")
        return check_task(wg_dir, task_id, record_degrade=True)

    def test_malformed_verify_blocks_and_never_consumes_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for _ in range(5):
                result = self._gate(
                    tmp,
                    "integration.malformed",
                    '```wg-contract\nverify = "not-a-list"\n```',
                )
                self.assertEqual(result.status, "malformed_contract")
                self.assertTrue(result.is_blocking)
                self.assertNotEqual(result.status, "no_criteria")
            state = load_degrade_state(Path(tmp))
        self.assertEqual(state, {})

    def test_contradictory_verify_declarations_block(self) -> None:
        description = (
            "```wg-contract\n"
            'verify = ["true"]\n'
            "```\n\n"
            "## Validation\n\n"
            "```wg-contract\n"
            'verify = ["false"]\n'
            "```"
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = self._gate(tmp, "integration.contradictory", description)
        self.assertEqual(result.status, "malformed_contract")
        self.assertTrue(result.is_blocking)
        self.assertIn("contradictory", result.reason)

    def test_canonical_validation_section_gates_cleanly(self) -> None:
        """Descriptions materialized by render_validation_contract gate on
        their verify command — the command is not lost in prose."""
        from driftdriver.planner_core import render_validation_contract

        description = render_validation_contract(
            "Implement the feature", "true", ["Feature works"]
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = self._gate(tmp, "integration.canonical", description)
        self.assertEqual(result.status, "pass")


class TestRouterCompletionBoundary(unittest.TestCase):
    """Ordinary router completion cannot silently bypass the acceptance gate.

    ``check_agent_completions`` polls remote HTTP agents and completes their
    tasks with ``wg done --skip-verify``. These tests pin the boundary:
    the acceptance check runs before ``wg done``, any ``--skip-verify`` use
    carries a recorded non-empty internal reason, and a completion that does
    not apply is reported as an explicit coordination wait — never as a
    silent success that would re-spin ``wg done`` on the next poll.
    """

    TASK_ID = "router.gated"

    def _make_repo(self, tmp: str, description: str) -> Path:
        repo = Path(tmp)
        wg_dir = repo / ".workgraph"
        wg_dir.mkdir(parents=True, exist_ok=True)
        task = {
            "kind": "task",
            "id": self.TASK_ID,
            "status": "in-progress",
            "title": "Routed task",
            "tags": ["agent:samantha"],
            "description": description,
        }
        (wg_dir / "graph.jsonl").write_text(json.dumps(task) + "\n", encoding="utf-8")
        return repo

    def _make_config(self):
        from driftdriver.task_router import ExecutorConfig, RoutingConfig

        return RoutingConfig(
            enabled=True,
            default_executor="wg-daemon",
            executors={
                "samantha": ExecutorConfig(
                    name="samantha",
                    type="http",
                    endpoint="http://localhost:3530/api/agent/task",
                    tag_match="agent:samantha",
                ),
            },
        )

    def _fake_agent(self, mock_urlopen: MagicMock) -> None:
        response = MagicMock()
        response.read.return_value = json.dumps(
            {"status": "done", "summary": "Task completed"}
        ).encode()
        response.__enter__ = lambda s: s
        response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = response

    def _run(self, repo: Path):
        from driftdriver.task_router import check_agent_completions

        return check_agent_completions(repo, self._make_config())

    @patch("driftdriver.task_router.subprocess.run")
    @patch("driftdriver.task_router.urlopen")
    def test_ordinary_completion_gates_before_wg_done_with_recorded_reason(
        self, mock_urlopen: MagicMock, mock_run: MagicMock
    ) -> None:
        """The acceptance check runs before wg done; --skip-verify use is
        recorded with its non-empty internal reason in the task log."""
        from driftdriver.task_router import _ROUTER_SKIP_VERIFY_REASON

        order: list[tuple[str, object]] = []
        real_check_task = check_task

        def recording_gate(wg_dir, task_id, *, record_degrade=True):
            order.append(("gate", task_id))
            return real_check_task(wg_dir, task_id, record_degrade=record_degrade)

        def recording_run(cmd, **_kwargs):
            order.append(("wg", list(cmd)))
            return MagicMock(returncode=0, stderr="")

        mock_run.side_effect = recording_run
        self._fake_agent(mock_urlopen)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp, '```wg-contract\nverify = ["true"]\n```')
            with patch(
                "driftdriver.task_router.check_task", side_effect=recording_gate
            ):
                results = self._run(repo)

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].completed)
        gate_positions = [i for i, entry in enumerate(order) if entry[0] == "gate"]
        done_positions = [
            i
            for i, entry in enumerate(order)
            if entry[0] == "wg" and "done" in entry[1]
        ]
        self.assertEqual(len(gate_positions), 1, order)
        self.assertEqual(len(done_positions), 1, order)
        self.assertLess(gate_positions[0], done_positions[0])
        done_cmd = order[done_positions[0]][1]
        self.assertIn("--skip-verify", done_cmd)
        # The bypass reason is recorded on the task log that precedes done.
        log_calls = [
            entry[1]
            for entry in order
            if entry[0] == "wg" and "log" in entry[1]
        ]
        self.assertTrue(
            any(_ROUTER_SKIP_VERIFY_REASON[:40] in " ".join(cmd) for cmd in log_calls),
            log_calls,
        )

    @patch("driftdriver.task_router.subprocess.run")
    @patch("driftdriver.task_router.urlopen")
    def test_blocking_gate_prevents_wg_done(
        self, mock_urlopen: MagicMock, mock_run: MagicMock
    ) -> None:
        """A blocking gate (malformed contract) keeps the task uncompleted;
        wg done never fires."""
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        self._fake_agent(mock_urlopen)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp, '```wg-contract\nverify = "not-a-list"\n```')
            results = self._run(repo)

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].completed)
        self.assertIn("acceptance gate blocked", results[0].error or "")
        done_calls = [
            c.args[0] for c in mock_run.call_args_list if "done" in (c.args[0] or [])
        ]
        self.assertEqual(done_calls, [])

    @patch("driftdriver.task_router.subprocess.run")
    @patch("driftdriver.task_router.urlopen")
    def test_done_contention_is_coordination_wait_not_silent_success(
        self, mock_urlopen: MagicMock, mock_run: MagicMock
    ) -> None:
        """A failed wg done (e.g. shared-root contention) is reported as an
        explicit coordination wait, never as completed=True."""

        def failing_done(cmd, **_kwargs):
            if "done" in cmd:
                return MagicMock(returncode=1, stderr="lock contention on shared root")
            return MagicMock(returncode=0, stderr="")

        mock_run.side_effect = failing_done
        self._fake_agent(mock_urlopen)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp, '```wg-contract\nverify = ["true"]\n```')
            results = self._run(repo)

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].completed)
        self.assertIn("coordination", (results[0].error or ""))
        self.assertIn("lock contention", (results[0].error or ""))
        # Exactly one completion attempt per poll: no in-poll retry spin.
        done_calls = [
            c.args[0] for c in mock_run.call_args_list if "done" in (c.args[0] or [])
        ]
        self.assertEqual(len(done_calls), 1)
        # The wait is recorded on the task log, not just the return value.
        log_calls = [
            " ".join(c.args[0])
            for c in mock_run.call_args_list
            if "log" in (c.args[0] or [])
        ]
        self.assertTrue(
            any("waiting" in msg and "lock contention" in msg for msg in log_calls),
            log_calls,
        )

    def test_skip_verify_requires_non_empty_internal_reason(self) -> None:
        """The --skip-verify guard refuses blank reasons; only a non-empty
        recorded reason can authorize the verify-gate bypass."""
        from driftdriver.task_router import _skip_verify_args

        self.assertEqual(_skip_verify_args(None), [])
        for blank in ("", "   \t "):
            with self.assertRaises(ValueError):
                _skip_verify_args(blank)
        self.assertEqual(_skip_verify_args("named recovery path"), ["--skip-verify"])


if __name__ == "__main__":
    unittest.main()


class TestConcurrentDegradeAccess(unittest.TestCase):
    """Two simultaneous degrade() invocations increment the counter exactly twice.

    The per-task degrade state is shared mutable state on the completion path;
    the atomic write (under the degrade lock) must not lose an increment to a
    concurrent completion. This exercises the real path: check_task against a
    real workgraph dir, two threads, a barrier to maximize contention.
    """

    def test_two_concurrent_degrades_increment_exactly_twice(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            barrier = threading.Barrier(2)
            results = []

            def _complete() -> None:
                barrier.wait()
                results.append(check_task(wg_dir, TASK_DEGRADE, record_degrade=True))

            threads = [threading.Thread(target=_complete) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            state = load_degrade_state(Path(tmp))

        self.assertEqual(len(results), 2)
        self.assertEqual(
            state.get(TASK_DEGRADE),
            2,
            "exactly two increments must survive two concurrent degrades",
        )
        self.assertTrue(all(r.status == "degraded" for r in results), [r.status for r in results])



class TestDegradeEscalationWiring(unittest.TestCase):
    """Acceptance-gate degrades escalate loudly; inspections stay quiet.

    Every recorded degrade (a genuine completion attempt consuming budget)
    appends an audit entry and wg-logs the task. A completion attempt
    blocked at the ceiling additionally creates a waived followup and
    notifies through wg's configured channels. Read-only checks escalate
    nothing - inspection must be silent.
    """

    def _patch_escalation(self):
        """Capture the external effects; the audit file stays real on disk."""
        from unittest.mock import patch

        calls = {"log": [], "followup": [], "notify": []}
        patchers = [
            patch(
                "driftdriver.cli._helpers._wg_log_message",
                lambda **kw: calls["log"].append(kw),
            ),
            patch(
                "driftdriver.drift_task_guard.guarded_add_drift_task",
                lambda **kw: calls["followup"].append(kw) or "created",
            ),
            patch(
                "driftdriver.notifications.notify_wg",
                lambda task_id, message, **kw: calls["notify"].append((task_id, message)) or True,
            ),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return calls

    def _audit_lines(self, repo):
        from driftdriver.acceptance_gate import _audit_path

        path = _audit_path(Path(repo))
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def test_recorded_degrade_audits_and_wg_logs(self) -> None:
        calls = self._patch_escalation()
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            result = check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            lines = self._audit_lines(tmp)
        self.assertEqual(result.status, "degraded")
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["event"], "degraded")
        self.assertEqual(lines[0]["task_id"], TASK_DEGRADE)
        self.assertEqual(len(calls["log"]), 1)
        self.assertIn("override 1/3", calls["log"][0]["message"])

    def test_ceiling_block_creates_followup_and_notifies(self) -> None:
        calls = self._patch_escalation()
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            for _ in range(3):
                check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            blocked = check_task(wg_dir, TASK_DEGRADE, record_degrade=True)
            lines = self._audit_lines(tmp)
        self.assertEqual(blocked.status, "blocked")
        ceiling_events = [line for line in lines if line["event"] == "ceiling_blocked"]
        self.assertEqual(len(ceiling_events), 1)
        self.assertEqual(len(calls["followup"]), 1)
        self.assertEqual(
            calls["followup"][0]["task_id"],
            "acceptance-waived-" + TASK_DEGRADE,
        )
        self.assertEqual(len(calls["notify"]), 1)
        self.assertEqual(calls["notify"][0][0], TASK_DEGRADE)

    def test_read_only_checks_escalate_nothing(self) -> None:
        calls = self._patch_escalation()
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            for _ in range(5):
                check_task(wg_dir, TASK_DEGRADE, record_degrade=False)
            lines = self._audit_lines(tmp)
        self.assertEqual(lines, [])
        self.assertEqual(calls["log"], [])
        self.assertEqual(calls["followup"], [])
        self.assertEqual(calls["notify"], [])



class TestWorktreeEvaluation(unittest.TestCase):
    """Worktree-dispatched attempts are judged on their own tree (review D3-3).

    The completing agent names its checkout via eval_root; verify commands
    run there while the degrade state and audit ledger stay on the canonical
    repo. A worktree-only artifact passes with eval_root and fails without.
    """

    def test_verify_commands_run_in_the_attempt_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            # The attempt's tree: a worktree-shaped dir holding the artifact.
            attempt = Path(tmp) / "attempt-tree"
            attempt.mkdir()
            (attempt / "artifact.txt").write_text("present", encoding="utf-8")
            # A task whose verify depends on the worktree-only artifact.
            import json as _json
            with (wg_dir / "graph.jsonl").open("a") as fh:
                fh.write(_json.dumps({
                    "kind": "task",
                    "id": "integration.worktree",
                    "title": "Worktree task",
                    "description": (
                        "```wg-contract\n"
                        'verify = ["test -f artifact.txt"]\n'
                        "```\n"
                    ),
                }) + "\n")

            without_root = check_task(wg_dir, "integration.worktree", record_degrade=False)
            with_root = check_task(
                wg_dir,
                "integration.worktree",
                record_degrade=False,
                eval_root=attempt,
            )
        self.assertNotEqual(without_root.status, "pass")
        self.assertEqual(with_root.status, "pass")

    def test_degrade_state_stays_canonical_under_eval_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _make_workgraph(tmp)
            attempt = Path(tmp) / "attempt-tree"
            attempt.mkdir()
            result = check_task(
                wg_dir,
                TASK_DEGRADE,
                record_degrade=True,
                eval_root=attempt,
            )
            state = load_degrade_state(Path(tmp))
            attempt_state = load_degrade_state(attempt)
        self.assertEqual(result.status, "degraded")
        self.assertEqual(state.get(TASK_DEGRADE), 1)
        self.assertEqual(attempt_state, {})

