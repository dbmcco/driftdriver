# Acceptance gate — bounded adversarial review

Reviewed by tools-doer-3 (avery), 2026-12-25, against driftdriver main 1211da7.
Scope: the acceptance gate design and wiring as it stands after tonight's rows —
driftdriver/acceptance_gate.py (per-task verify-command gate with quarantine
degrade state, plus the additive AcceptanceEvaluator/DegradeCounter contract layer),
driftdriver/gate_degrade.py + driftdriver/cli/check.py:905-940 (the drifts-check
gate's per-repo degrade ceiling), and driftdriver/acceptance.py (the task-mapping
node evaluator). Pattern reference: driftdriver/signal_gate.py.

## 1. Determinism gaps — verdict: CONCERN

- PASS-within-concern: check_task (acceptance_gate.py:660-721) judges an attempt by
  the contract snapshot pinned at claim time and records live-contract changes as
  drift rather than re-judging — deterministic by construction; malformed contracts
  fail closed (:685-693).
- CONCERN: AcceptanceEvaluator._run_check (acceptance_gate.py:~797-812) collapses
  every handler exception into CriterionResult(passed=False) with no reason recorded —
  the CriterionResult.stderr field exists but is left empty, so a failing typed check
  is indistinguishable from a malformed criterion in the output. Deterministic, but
  diagnosis-blind.
  Remediation: populate command/stderr in the except path (one line: return
  CriterionResult(command=repr(criterion), passed=False, stderr=str(exc))).
- PASS: gate_degrade and DegradeCounter wall-clock stamps (last_degraded_at,
  updated_at) never feed a verdict — counts only. acceptance.py's evaluator is
  line-parse deterministic; its subprocess verify is timeout-bounded.

## 2. Ceiling bypass vectors — verdict: CONCERN (the review's top finding)

- CONCERN, near-fail: the per-task degrade state fails CLOSED on corruption —
  the quarantine marker (acceptance_gate.py:116-124) makes corrupt state a hard
  block until an operator resets, explicitly to prevent CRIT-1 (silently restored
  budgets). The NEW per-repo layers fail OPEN instead: gate_degrade.py:124-131
  read_repo_degrades returns 0 on corrupt/missing ledger, and DegradeCounter._load
  (acceptance_gate.py:~893) returns 0 on corrupt state. Deleting or corrupting
  gate-repo-degrade-ledger.json or acceptance_degrade_state.json silently restores
  the repo budget — the same bypass class the per-task system was hardened against.
  Not scored fail because both files sit under .workgraph (operator-writable
  either way) and both rows' contracts specified fail-open mirroring of the
  per-task *counter file* rather than the quarantine pattern; but the asymmetry
  is real.
  Remediation: mirror the quarantine-marker pattern for both per-repo state
  files: on corrupt read, write a .quarantine sibling and have is_hard_locked()/
  read paths report locked until reset. One small followup covers both.
- PASS: per-task reset-on-pass (check.py _reset_gate_failures) only fires on a
  genuine gate pass — a pass means the blocking drift is gone on that run's
  evidence; the repo ceiling still bounds cross-task accumulation.
- NOTE: check.py:905-940 escalation side effects are best-effort by design
  (deadlock-safety); if write_control_state throws after the ledger crossed, the
  mode flip is lost while the ledger says crossed — the loud wg-log message and
  the ceiling followup still fire first in the same try block. Acceptable; the
  deadlock-safety invariant outranks escalation completeness (stated in-code).

## 3. Wiring breakage of existing completions — verdict: PASS

- Callers of the existing gate API are unchanged and green: task_router.py:16,534,
  executor_shim.py:10, cli/check.py:1142, cli/acceptance_cmd.py:11 all import the
  same names; the additive layer (AcceptanceEvaluator, DegradeCounter) added
  symbols without touching any existing signature.
- The drifts-check gate return dict gained keys (repo_degrades, repo_ceiling,
  escalated — check.py:933-936); additive only, callers read named keys.
- Evidence: the gate trio (test_acceptance_gate, test_acceptance_gate_integration,
  test_check_gate) 87 passed; the ceiling/ledger suites 31 passed together; full
  suite 2755 passed with only the pre-existing plan-preflight failure. No
  completion path regressed tonight.

## 4. Pattern divergence from signal_gate.py — verdict: CONCERN

- signal_gate.py:19-53 is the house pattern: pure functions, content-hash state,
  volatile-field stripping, fail-open load, atomic save. The acceptance gates
  follow it on atomicity (tmp+replace everywhere) and purity-on-import, but
  diverge on failure posture: signal_gate fails open (suppress-vs-fire is cheap),
  the per-task acceptance state fails closed (quarantine), and the per-repo
  layers fail open — three postures in one family. The divergence is deliberate
  per-system (dedup vs budget), but it is undocumented as a decision.
  Remediation: one paragraph in the acceptance_gate module header naming which
  posture each state file takes and why (the per-repo quarantine followup from
  dimension 2 collapses most of this).

## 5. Overbuilding — verdict: CONCERN

- As of tonight the repo carries four degrade/counter surfaces: the per-task
  acceptance degrade state (quarantine, ceiling fallback 3), the per-repo
  DegradeCounter (.workgraph/acceptance_degrade_state.json, ceiling 5), the
  per-repo gate_degrade ledger (.gate-failures/_repo.json, ceiling 5, wired to
  the drifts-check gate), and the per-task .gate-failures counters in check.py —
  plus two evaluator modules (acceptance.py, acceptance_gate.py) with different
  input shapes (task mapping vs typed criteria). Each was individually
  contract-demanded and each row landed green, but the family now has three
  state files, two ceiling keys and two fallback defaults (3 vs 5), and two
  distinct 'repo degrade' concepts.
  Remediation: a consolidation decision belongs to the owner, not this review:
  either a short decision-matrix doc (which gate reads which counter, which
  ceiling key, which fallback) or a followup merging the two per-repo counters
  into one storage with two views. Filed as a followup recommendation below.

## Backward compatibility — explicit confirmation

CONFIRMED: tasks without acceptance_criteria pass through without blocking, on
all three surfaces: check_task returns status no_criteria (non-blocking,
acceptance_gate.py:315-320 region and :662-667 for a missing graph);
AcceptanceEvaluator.evaluate([] or None) returns the no_criteria passthrough
(is_blocking False); acceptance.py's evaluate_acceptance returns passed=True
with an info reason when nothing is declared. Empty criteria never consume a
degrade slot on any surface.

## Critical findings register

Every use of the word critical in this document: (1) the dimension-2 concern is
the one finding this review would call critical-adjacent — the per-repo fail-open
bypass. It is flagged, not left silent, with a concrete remediation (quarantine
marker for the two per-repo state files) and is escalated to the owner as a
followup recommendation rather than silently waived: the two rows that built
those layers specified fail-open mirroring of the per-task counter file, so the
waiver reason is contract fidelity, and the remediation is queued, not dropped.
No other finding reaches critical: the determinism and divergence concerns are
diagnosis/doc debt; the overbuilding concern is an owner decision.

## Followup recommendations (for the owner)

1. Quarantine-marker parity for gate-repo-degrade-ledger.json and
   acceptance_degrade_state.json (from dimension 2) — small, test-covered.
2. Stderr population in AcceptanceEvaluator's exception path (dimension 1) — one line.
3. Degrade-surface decision matrix or consolidation followup (dimension 5) —
   owner's call which shape.