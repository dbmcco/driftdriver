# ABOUTME: Verify-command snapshot at claim: the gate runs what the contract said when work began.
# ABOUTME: snapshot_verify pins a task's verify commands at claim; check_task honors the pin.

import json
import tempfile
import unittest
from pathlib import Path

from driftdriver.acceptance_gate import check_task, snapshot_verify


_CONTRACT_TEMPLATE = '''
Do the work.

```wg-contract
schema = 1
mode = "core"
touch = ["src/**"]
verify = [{verify}]
```
'''


def _wg_dir(tmp: str, verify: str, task_id: str = "t1") -> Path:
    wg_dir = Path(tmp) / ".workgraph"
    wg_dir.mkdir(parents=True, exist_ok=True)
    task = {
        "id": task_id,
        "description": _CONTRACT_TEMPLATE.format(verify=verify),
    }
    (wg_dir / "graph.jsonl").write_text(json.dumps(task) + "\n")
    return wg_dir


class SnapshotVerifyTests(unittest.TestCase):
    """snapshot_verify pins the claim-time contract."""

    def test_snapshot_records_extracted_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _wg_dir(tmp, '"true", "echo ok"')
            payload = snapshot_verify(wg_dir, "t1")
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["task_id"], "t1")
            self.assertEqual(payload["commands"], ["true", "echo ok"])
            self.assertTrue(payload["snapshot_at"])
            on_disk = json.loads(
                (wg_dir / "verify-snapshots" / "t1.json").read_text()
            )
            self.assertEqual(on_disk["commands"], ["true", "echo ok"])

    def test_re_snapshot_rewrites_the_pin(self) -> None:
        # Each claim re-pins the contract as it stands at that claim.
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _wg_dir(tmp, '"true"')
            snapshot_verify(wg_dir, "t1")
            _wg_dir(tmp, '"false"', task_id="t1")
            payload = snapshot_verify(wg_dir, "t1")
            assert payload is not None
            self.assertEqual(payload["commands"], ["false"])

    def test_snapshot_of_malformed_contract_is_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = Path(tmp) / ".workgraph"
            wg_dir.mkdir(parents=True)
            task = {
                "id": "t1",
                "description": '```wg-contract\nverify = "not a list"\n```',
            }
            (wg_dir / "graph.jsonl").write_text(json.dumps(task) + "\n")
            payload = snapshot_verify(wg_dir, "t1")
            assert payload is not None
            self.assertTrue(payload["malformed"])
            self.assertIn("list of quoted commands", payload["error"])

    def test_missing_graph_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = Path(tmp) / ".workgraph"
            wg_dir.mkdir(parents=True)
            self.assertIsNone(snapshot_verify(wg_dir, "t1"))


class CheckTaskSnapshotTests(unittest.TestCase):
    """check_task runs the snapshot's commands, not the mutated live contract."""

    def test_gate_runs_claim_time_commands_under_contract_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _wg_dir(tmp, '"true"')
            snapshot_verify(wg_dir, "t1")
            # The contract mutates mid-flight to a command that would fail.
            _wg_dir(tmp, '"false"', task_id="t1")
            result = check_task(wg_dir, "t1")
            self.assertEqual(result.status, "pass")
            self.assertTrue(result.contract_drift)
            self.assertEqual(result.total_count, 1)
            self.assertEqual(result.results[0].command, "true")

    def test_gate_without_snapshot_uses_live_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _wg_dir(tmp, '"true"')
            result = check_task(wg_dir, "t1")
            self.assertEqual(result.status, "pass")
            self.assertFalse(result.contract_drift)

    def test_malformed_snapshot_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = Path(tmp) / ".workgraph"
            wg_dir.mkdir(parents=True)
            task = {
                "id": "t1",
                "description": '```wg-contract\nverify = "not a list"\n```',
            }
            (wg_dir / "graph.jsonl").write_text(json.dumps(task) + "\n")
            snapshot_verify(wg_dir, "t1")
            # Even a fixed live contract cannot un-pin a malformed claim.
            _wg_dir(tmp, '"true"', task_id="t1")
            result = check_task(wg_dir, "t1")
            self.assertEqual(result.status, "malformed_contract")
            self.assertTrue(result.is_blocking)

    def test_drift_reason_names_both_sides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wg_dir = _wg_dir(tmp, '"true"')
            snapshot_verify(wg_dir, "t1")
            _wg_dir(tmp, '"echo drifted"', task_id="t1")
            result = check_task(wg_dir, "t1")
            self.assertTrue(result.contract_drift)
            self.assertIn("claim", result.reason)


if __name__ == "__main__":
    unittest.main()
