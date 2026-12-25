"""Deterministic acceptance-criteria evaluator: zero LLM scoring.

Evaluates a workgraph task against its declared acceptance surface with no
model calls. Criteria arrive two ways and both are parsed: structured
planner-emitted fields (acceptance/verify/touch/deliverable on the task
mapping, or the same keys inside a wg-contract fenced block in the
description) and a ## Validation section in the description body.

Evaluation is exactly two deterministic checks: (1) every declared artifact
path exists on disk under cwd; (2) every verify command exits 0 within the
timeout. Prose criteria are not scored here -- probabilistic judgment is
the agency evaluator's job (a named non-goal) -- so they are recorded as
delegated info reasons and never fail the result. The only side effect is a
timeout-bounded subprocess per verify command.

Severity words reuse the vocabulary of driftdriver.policy_enforcement
(info / warning / error / critical) as reason prefixes.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from driftdriver.policy_enforcement import SEVERITY_RANK

#: Bounded wall for any single verify command; the only side effect's leash.
VERIFY_TIMEOUT_SECONDS = 120

_CONTRACT_KEYS = ('acceptance', 'verify', 'touch', 'deliverable')
_FENCE = '```'
_CONTRACT_FENCE = _FENCE + 'wg-contract'


@dataclass
class AcceptanceResult:
    """A deterministic verdict: passed plus prefixed human-readable reasons."""

    passed: bool
    reasons: list[str] = field(default_factory=list)


def _reason(severity: str, message: str) -> str:
    word = str(severity).strip().lower()
    if word not in SEVERITY_RANK:
        word = 'info'
    return word + ': ' + str(message)


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _parse_list_literal(values: str) -> list[str]:
    """Scan quoted spans: criterion text may contain commas, so a naive
    comma split would shred items like 'pass, fail, missing-artifact'."""
    items: list[str] = []
    rest = values
    while True:
        start = rest.find(chr(34))
        if start < 0:
            break
        end = rest.find(chr(34), start + 1)
        if end < 0:
            break
        item = rest[start + 1 : end].strip()
        if item:
            items.append(item)
        rest = rest[end + 1 :]
    return items


def _contract_fields(description: str) -> dict[str, list[str]]:
    """Parse acceptance/verify/touch/deliverable from a wg-contract fence.

    Lists may span multiple lines (planner contracts write one criterion per
    line), so an opening line whose bracket has not closed keeps consuming
    lines until it does.
    """
    fields: dict[str, list[str]] = {}
    in_block = False
    pending_name: str | None = None
    pending_values: list[str] = []
    for raw_line in description.splitlines():
        line = raw_line.strip()
        if not in_block:
            if line == _CONTRACT_FENCE:
                in_block = True
            continue
        if line.startswith(_FENCE) and pending_name is None:
            break
        if pending_name is not None:
            pending_values.append(line)
            joined = ' '.join(pending_values)
            if joined.endswith(']'):
                fields[pending_name] = _parse_list_literal(joined)
                pending_name = None
                pending_values = []
            continue
        if '=' not in line:
            continue
        field_label, _, rest = line.partition('=')
        name = field_label.strip()
        values = rest.strip()
        if name not in _CONTRACT_KEYS:
            continue
        if values.startswith('[') and values.endswith(']'):
            fields[name] = _parse_list_literal(values)
        elif values.startswith('['):
            pending_name = name
            pending_values = [values]
    return fields


def _validation_criteria(description: str) -> list[str]:
    """Checkbox/bulleted criteria: under a ## Validation heading, or checkbox
    bullets anywhere in the body outside the contract fence (planner tasks
    commonly carry a trailing checkbox command item with no heading).
    """
    criteria: list[str] = []
    in_section = False
    in_fence = False
    for raw_line in description.splitlines():
        line = raw_line.strip()
        if line == _CONTRACT_FENCE:
            in_fence = True
            in_section = False
            continue
        if in_fence:
            if line.startswith(_FENCE):
                in_fence = False
            continue
        if line.startswith('#') and not line.startswith('#!'):
            in_section = line.startswith('## Validation')
            continue
        if line.startswith(_FENCE):
            in_section = False
            continue
        is_bullet = line.startswith('- ') or line.startswith('* ')
        is_checkbox = line.startswith('- [') or line.startswith('* [')
        if not (is_bullet and (in_section or is_checkbox)):
            continue
        item = line[2:].strip()
        if item.startswith('['):
            item = item[1:].lstrip(' xX').strip(']').strip()
        if item:
            criteria.append(item)
    return criteria


def _command_from_criterion(text: str) -> str | None:
    """A criterion that names a runnable command: backticked span, or a
    leading bare command the deterministic evaluator recognizes.
    """
    if chr(96) in text:
        start = text.index(chr(96))
        end = text.find(chr(96), start + 1)
        if end > start:
            command = text[start + 1 : end].strip()
            return command or None
        return None
    for word in ('uv ', 'pytest ', 'python ', 'python3 ', 'sh ', 'bash ', 'make ', 'npm ', 'cargo ', 'git ', './'):
        if text.startswith(word):
            return text
    return None


def evaluate_acceptance(task: Mapping[str, Any], cwd: Path | str = '.') -> AcceptanceResult:
    """Deterministically evaluate one task against its declared acceptance.

    Pure with respect to the task and the tree: reads only the task mapping
    and the filesystem under cwd; the only side effect is running each
    verify command once via a timeout-bounded subprocess. Never mutates the
    task, never calls a model.
    """
    root = Path(cwd)
    description = str(task.get('description') or '')
    contract = _contract_fields(description)

    criteria: list[str] = []
    artifacts: list[str] = []
    commands: list[str] = []
    reasons: list[str] = []

    for source in (task, contract):
        criteria.extend(_as_list(source.get('acceptance')))
        for name in ('touch', 'deliverable'):
            artifacts.extend(_as_list(source.get(name)))
        commands.extend(_as_list(source.get('verify')))
    criteria.extend(_validation_criteria(description))

    for criterion in list(dict.fromkeys(criteria)):
        command = _command_from_criterion(criterion)
        if command and command not in commands:
            commands.append(command)
        elif not command:
            reasons.append(
                _reason(
                    'info',
                    'criterion requires judgment (delegated to the agency evaluator): ' + criterion,
                )
            )

    if not criteria and not artifacts and not commands:
        return AcceptanceResult(
            passed=True,
            reasons=[
                _reason('info', 'no acceptance criteria, verify commands, or artifacts declared')
            ],
        )

    for artifact in dict.fromkeys(artifacts):
        if not (root / artifact).exists():
            reasons.append(_reason('error', 'missing artifact: ' + artifact))

    for command in dict.fromkeys(commands):
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=str(root),
                capture_output=True,
                timeout=VERIFY_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            reasons.append(
                _reason('error', 'verify command timed out after ' + str(VERIFY_TIMEOUT_SECONDS) + 's: ' + command)
            )
            continue
        if proc.returncode != 0:
            reasons.append(
                _reason('error', 'verify command failed (exit ' + str(proc.returncode) + '): ' + command)
            )
        else:
            reasons.append(_reason('info', 'verify command passed: ' + command))

    passed = not any(reason.startswith('error') for reason in reasons)
    return AcceptanceResult(passed=passed, reasons=reasons)