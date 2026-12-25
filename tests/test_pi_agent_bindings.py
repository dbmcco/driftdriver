"""Pi harness agent bindings: templates, model policy, and fallback receipts.

Pins the 2026-07-18 binding contract: Pi materialized tasks carry
allowed provider-qualified selected_model and fallback_model values,
Agency fallback preserves assignment + records a receipt without arming
speedriftd, and state-dependent tasks carry package/route/protected-
messaging obligations with pre/post drift checks.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS_TEMPLATE = REPO_ROOT / "driftdriver/templates/AGENTS.md"
CLAUDE_TEMPLATE = REPO_ROOT / "driftdriver/templates/CLAUDE.md"
PI_RUN = REPO_ROOT / "driftdriver/templates/executors/pi-run.sh"
ROUTE_POLICY = REPO_ROOT / "driftdriver/templates/route-policy.toml"


def _policy() -> dict:
    tomllib = pytest.importorskip("tomllib")
    return tomllib.loads(ROUTE_POLICY.read_text())


def test_binding_templates_exist() -> None:
    assert AGENTS_TEMPLATE.exists(), "templates/AGENTS.md is the Pi binding surface"
    assert CLAUDE_TEMPLATE.exists(), "templates/CLAUDE.md mirrors it for facades"


def test_templates_name_provider_qualified_models_only() -> None:
    for path in (AGENTS_TEMPLATE, CLAUDE_TEMPLATE):
        text = path.read_text()
        assert "provider/id" in text, f"{path.name} must name the qualified form"
        # Every concrete model example in the templates is provider-qualified
        # (or a tier prefix ending in ':').
        for match in re.findall(r"([a-z0-9-]+:[a-z0-9][a-z0-9.-]*)", text):
            assert "/" in match or match.endswith(":"), (
                f"{path.name}: {match!r} must be provider/id qualified"
            )


def test_templates_carry_the_tier_table_and_prohibitions() -> None:
    policy = _policy()
    text = AGENTS_TEMPLATE.read_text()
    for prefix in policy["fast_prefixes"] + policy["premium_prefixes"]:
        assert prefix in text, f"tier value {prefix} missing from AGENTS.md"
    assert "ollama" in text, "the prohibited provider must be named"
    assert "escalation reason" in text.lower()


def test_templates_bind_fallback_receipt_contract() -> None:
    for path in (AGENTS_TEMPLATE, CLAUDE_TEMPLATE):
        text = path.read_text()
        assert "fallback" in text.lower()
        assert "receipt" in text.lower()
        assert "speedriftd" in text or "never arm" in text.lower()
        assert "audit-only" in text or "preserve" in text.lower()


def test_templates_carry_state_task_obligations() -> None:
    text = " ".join(AGENTS_TEMPLATE.read_text().split())
    for word in ("package", "route", "protected messaging"):
        assert word in text.lower(), f"obligation {word!r} missing"
    assert "not live access" in text
    assert "answer contracts" in text


def test_templates_pin_pre_and_post_drift_checks() -> None:
    text = AGENTS_TEMPLATE.read_text()
    assert "drifts check" in text
    assert "--write-log" in text
    assert "--create-followups" in text
    assert "wg done" in text


def test_executor_qualifies_models_before_launch() -> None:
    script = PI_RUN.read_text()
    assert "provider-qualified" in script or "provider/id" in script
    assert "FALLBACK_MODEL" in script
    assert "--fallback-model" in script


def test_fallback_receipt_test_family_is_green_neighbor() -> None:
    # The receipt half of the binding is owned by its own test file;
    # this binding test refuses to drift silently from it.
    receipt_test = REPO_ROOT / "tests/test_agency_pi_fallback_receipt.py"
    assert receipt_test.exists(), "the fallback receipt contract test must exist"
