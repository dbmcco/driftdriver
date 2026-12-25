"""Unit tests for the deterministic acceptance-criteria evaluator."""
from __future__ import annotations

from pathlib import Path

from driftdriver.acceptance import AcceptanceResult, evaluate_acceptance


def _task(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {"id": "t1", "description": ""}
    base.update(overrides)
    return base


def test_pass_on_existing_artifact_and_green_verify(tmp_path: Path) -> None:
    artifact = tmp_path / "driftdriver" / "acceptance.py"
    artifact.parent.mkdir()
    artifact.write_text("x = 1")
    result = evaluate_acceptance(
        _task(touch=["driftdriver/acceptance.py"], verify=["true"]),
        cwd=tmp_path,
    )
    assert isinstance(result, AcceptanceResult)
    assert result.passed is True
    assert not [r for r in result.reasons if r.startswith("error")]


def test_fail_on_nonzero_verify_exit(tmp_path: Path) -> None:
    result = evaluate_acceptance(_task(verify=["exit 3"]), cwd=tmp_path)
    assert result.passed is False
    assert any(r.startswith("error") and "exit 3" in r for r in result.reasons)


def test_missing_artifact_fails(tmp_path: Path) -> None:
    result = evaluate_acceptance(
        _task(touch=["driftdriver/acceptance.py"], verify=["true"]),
        cwd=tmp_path,
    )
    assert result.passed is False
    assert any(
        r.startswith("error") and "missing artifact" in r
        for r in result.reasons
    )


def test_verify_timeout_fails(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("driftdriver.acceptance.VERIFY_TIMEOUT_SECONDS", 1)
    result = evaluate_acceptance(_task(verify=["sleep 5"]), cwd=tmp_path)
    assert result.passed is False
    assert any("timed out" in r for r in result.reasons)


def test_no_verify_passes_when_artifacts_exist(tmp_path: Path) -> None:
    artifact = tmp_path / "out.txt"
    artifact.write_text("done")
    result = evaluate_acceptance(_task(touch=["out.txt"]), cwd=tmp_path)
    assert result.passed is True


def test_no_criteria_passes_with_info_reason(tmp_path: Path) -> None:
    result = evaluate_acceptance(_task(), cwd=tmp_path)
    assert result.passed is True
    assert any(r.startswith("info") for r in result.reasons)


def test_validation_section_command_is_run(tmp_path: Path) -> None:
    description = """Do the thing.

## Validation

- [ ] `true` passes
"""
    result = evaluate_acceptance(_task(description=description), cwd=tmp_path)
    assert result.passed is True


def test_validation_section_failing_command_fails(tmp_path: Path) -> None:
    description = """Do the thing.

## Validation

- [ ] `exit 2` passes
"""
    result = evaluate_acceptance(_task(description=description), cwd=tmp_path)
    assert result.passed is False
    assert any("exit 2" in r for r in result.reasons)


def test_prose_criterion_is_delegated_not_failed(tmp_path: Path) -> None:
    description = """Do the thing.

## Validation

- [ ] The design reads well to a reviewer
"""
    result = evaluate_acceptance(_task(description=description), cwd=tmp_path)
    assert result.passed is True
    assert any("judgment" in r and r.startswith("info") for r in result.reasons)


def test_contract_block_fields_are_parsed(tmp_path: Path) -> None:
    artifact = tmp_path / "src" / "thing.py"
    artifact.parent.mkdir()
    artifact.write_text("y = 2")
    description = (
        "```wg-contract"
        + chr(10)
        + "schema = 1"
        + chr(10)
        + 'touch = ["src/thing.py"]'
        + chr(10)
        + 'verify = ["true"]'
        + chr(10)
        + 'acceptance = ["artifact exists"]'
        + chr(10)
        + "```"
        + chr(10)
    )
    result = evaluate_acceptance(_task(description=description), cwd=tmp_path)
    assert result.passed is True


def test_structured_fields_are_used(tmp_path: Path) -> None:
    artifact = tmp_path / "deliverable.txt"
    artifact.write_text("d")
    result = evaluate_acceptance(
        _task(deliverable=["deliverable.txt"], acceptance=["delivered"]),
        cwd=tmp_path,
    )
    assert result.passed is True


def test_multiline_contract_lists_are_parsed(tmp_path: Path) -> None:
    artifact = tmp_path / "src" / "thing.py"
    artifact.parent.mkdir()
    artifact.write_text("y = 2")
    nl = chr(10)
    description = (
        "```wg-contract"
        + nl
        + "schema = 1"
        + nl
        + 'touch = ["src/thing.py"]'
        + nl
        + 'acceptance = ["first criterion",'
        + nl
        + '  "second criterion"]'
        + nl
        + 'verify = ["true"]'
        + nl
        + "```"
        + nl
    )
    result = evaluate_acceptance(_task(description=description), cwd=tmp_path)
    assert result.passed is True
    assert any("verify command passed" in r for r in result.reasons)
    assert any("first criterion" in r and r.startswith("info") for r in result.reasons)
    assert any("second criterion" in r and r.startswith("info") for r in result.reasons)


def test_checkbox_command_outside_validation_heading_is_run(tmp_path: Path) -> None:
    nl = chr(10)
    description = "Implement the thing." + nl + nl + "- [ ] `true` passes" + nl
    result = evaluate_acceptance(_task(description=description), cwd=tmp_path)
    assert result.passed is True
    assert any("verify command passed" in r for r in result.reasons)


def test_embedded_commas_stay_one_criterion(tmp_path: Path) -> None:
    nl = chr(10)
    description = (
        "```wg-contract"
        + nl
        + 'acceptance = ["unit tests cover pass, fail, missing-artifact"]'
        + nl
        + "```"
        + nl
    )
    result = evaluate_acceptance(_task(description=description), cwd=tmp_path)
    assert result.passed is True
    delegated = [r for r in result.reasons if "judgment" in r]
    assert len(delegated) == 1
    assert "pass, fail, missing-artifact" in delegated[0]


def test_missing_deliverable_fails(tmp_path: Path) -> None:
    result = evaluate_acceptance(
        _task(deliverable=["absent.txt"]),
        cwd=tmp_path,
    )
    assert result.passed is False
    assert any("missing artifact" in r for r in result.reasons)
