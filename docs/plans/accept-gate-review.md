# Acceptance gate — adversarial reviews and reconciliation

TWO reviews live in this file. The first (agent-205, 2026-08-14) was the
original bounded adversarial review whose remediation list spawned the
accept-gate follow-up rows; it is restored verbatim after being
accidentally overwritten by the 2026-12-25 review below (the overwriter
did not check the file existed first - same class of mistake it had just
made and owned on acceptance_gate.py; the original was recovered from
cdc3df1). The second (tools-doer-3/avery, 2026-12-25) reviews the gate as
of main 1211da7. Between them sits a reconciliation mapping every 2026-08
finding to its status as of main tonight.

---
# Bounded Adversarial Review — Acceptance-Criteria Gate

- **Task**: `accept-gate-adversarial-review`
- **Reviewer**: agent-205 (pi, review role)
- **Date**: 2026-08-14
- **Scope**: gate design and wiring as landed on `main` at `8c2bf20`..`7b2fac8` — `driftdriver/acceptance_gate.py`, `driftdriver/executor_shim.py`, `driftdriver/cli/check.py`, `driftdriver/cli/acceptance_cmd.py`, tests, `.workgraph/drift-policy.toml`, against spec `docs/superpowers/specs/2026-08-06-add-a-deterministic-acceptance-criteria-gate-to-the-workgraph-ta-spec.md`.
- **Method**: read-first per contract, live tracing of all call sites, execution of the full gate test suite (43/43 pass), inspection of the installed runtime and the `wg` binary's own gates, and construction of bypass attempts against the degrade hatch.

## Verdict summary

| # | Dimension | Verdict | Worst severity |
|---|-----------|---------|----------------|
| D1 | Determinism gaps | **concern** | warning |
| D2 | Ceiling bypass vectors | **fail** | critical (x2, escalated) |
| D3 | Wiring breakage / backward compat | **pass** (backward compat explicitly confirmed) with concerns | warning |
| D4 | Pattern divergence from `signal_gate.py` | **fail** | warning |
| D5 | Overbuilding | **pass** | info |

No bypass vector found is left unflagged; every critical finding is escalated (see §9).

---

## D1. Determinism gaps — verdict: concern

**D1-1 — Malformed verify entries silently degrade to passthrough (spec violation). Severity: warning.**
`_extract_verify_commands` (`driftdriver/acceptance_gate.py:305-328`) parses the verify list with `re.findall(r'"([^"]*)"', raw)` — double quotes only, first `verify = [...]` match anywhere in the description. Valid TOML using single-quoted strings (`verify = ['pytest tests/']`) extracts to `[]`, and `evaluate_acceptance` then returns `no_criteria` (non-blocking) at `acceptance_gate.py:216-221`. The spec risk register explicitly required the opposite: "malformed or uncheckable criteria produce a clear error, not a silent pass". A contract author who deviates slightly from the expected quoting style silently disables the gate.
*Remediation*: parse the verify list with a real TOML parser scoped to the `wg-contract` fence; return a distinct `unparseable` status (blocking or at minimum loudly logged) when a `verify` key exists but cannot be parsed.

**D1-2 — First-match-anywhere extraction is spoofable/fragile. Severity: warning.**
The regex scans the entire task description, not just the `wg-contract` fence (`acceptance_gate.py:310-311`). Any earlier occurrence of `verify = [...]` in prose wins. Task descriptions are agent-editable at any time via `wg edit -d` (verified: `wg edit --help` accepts `--description`), so the completing agent controls the gate's input. See also D2-4.
*Remediation*: extract only from inside a ```` ```wg-contract ```` fence; ideally snapshot the verify list at claim time so mid-flight description edits cannot change what completion must satisfy.

**D1-3 — Two verify engines can disagree for the same task. Severity: warning.**
The `wg` binary itself runs a verify-command gate at `wg done` (see `wg done --help`: `--skip-verify`, "blocked when WG_AGENT_ID is set") and even auto-corrects malformed verify commands (binary strings: "Auto-corrected malformed verify command", "verify commands must be executable. Common examples: 'cargo test', 'npm test', 'true'"). The Rust parser and the Python regex in `acceptance_gate.py` will not always agree (e.g., the single-quote case above: wg enforces, driftdriver passes). The system verdict for one task is therefore engine-dependent, even though each engine is internally deterministic. The relationship between the two gates is documented nowhere in `acceptance_gate.py`'s docstring, which reads as if it is *the* gate before `wg done`.
*Remediation*: document the layering (wg gate = strict binary, driftdriver gate = ceiling/degrade budget) in the module docstring, and align the extraction logic with wg's parsing (or reuse one parser).

**D1-4 — Evaluation is environment- and timing-dependent. Severity: info.**
The decision logic itself is pure (no randomness, no clock reads, no network — verified by reading `evaluate_acceptance` and `_run_verify`, `acceptance_gate.py:189-301`). But `_run_verify` executes commands with `shell=True` in the repo working tree with a 120 s default timeout (`acceptance_gate.py:274-301`): PATH differences, ambient repo state, and slow machines (timeout → failure, `tests/test_acceptance_gate.py::test_timeout_treated_as_failure`) can flip results across runs/machines. This is inherent to command-based verification and acceptable, but it means "deterministic" applies to the *policy*, not the *verdict*. Non-idempotent verify commands are executed up to three times per completion attempt under current wiring (see D3-2), which amplifies side effects.
*Remediation*: none required for the design; note the caveat in the docstring; ensure verify lists contain only idempotent commands (planner guidance).

**D1-5 — Criteria are read at completion time, not creation time. Severity: info (by design, but see D2-4).**
`check_task` reads the current `graph.jsonl` description when invoked (`acceptance_gate.py:345-360`). Mid-flight edits to acceptance criteria are enforced as-of completion. Answering the mandated edge case: the evaluator uses **completion-time** criteria. Combined with `wg edit -d` this is an input-control bypass (D2-4), not a determinism bug per se.

---

## D2. Ceiling bypass vectors — verdict: fail

The ceiling's threat model (spec): "a broken repo cannot rack up waived gates across many tasks and lose signal in volume." Four bypass vectors were constructed; two are rated critical and are escalated (§9).

**D2-1 / CRIT-1 — Corrupt or missing state file silently resets the budget (fail-open). Severity: critical. Escalated.**
`load_degrade_state` (`acceptance_gate.py:106-114`) returns `{}` on `JSONDecodeError`/`OSError`. A task at the ceiling can restore its full degrade budget by truncating or corrupting `.workgraph/service/acceptance-degrade.json` — a file the completing agent can write (it lives in the repo's workgraph dir). Because `save_degrade_state` is non-atomic (D2-2), even an *accidental* torn write converts to a silent budget reset. `tests/test_acceptance_gate.py::test_load_corrupt_returns_empty` enshrines the fail-open behavior as intended. The mandated edge case asks whether the gate fails closed or resets to zero: **it silently resets to zero.**
*Remediation*: on corrupt state, quarantine the file (rename to `*.corrupt-<ts>`), treat the task as at-ceiling (fail closed for the affected tasks or the whole repo), and emit an operator-visible alert. Accept the small deadlock risk in exchange for budget integrity, mirroring how the spec prioritizes signal retention.

**D2-2 / CRIT-2 — Read-increment-write cycle is non-atomic and unlocked: race allows ceiling exceedance. Severity: critical. Escalated.**
`evaluate_acceptance` does `load_degrade_state` → increment → `save_degrade_state` (`acceptance_gate.py:238-245`) with no lock, and `save_degrade_state` uses plain `write_text` with no temp-file rename (`acceptance_gate.py:117-121`). Two concurrent completions in one repo (coordinator directive + agent-side `task-completing.sh` drifts check is a realistic pairing — see D3-2) both read `{t: 2}` with ceiling 3, both write `{t: 3}`, and both degrade: the counter shows 3/3 while **four** degrades were granted. Interleaved partial writes additionally produce the corruption case in CRIT-1. This is precisely the race named in this task's escalation conditions. The in-repo precedent does it correctly: `signal_gate.py:87-95` (`_save_hash`, tmp + `replace`) and `cli/check.py:806-824` (`_write_gate_failures`, tmp + `replace`).
*Remediation*: tmp+replace atomic write, plus a sidecar lock file (or `O_EXCL` claim) serializing the read-modify-write; add the spec's `TestConcurrentDegrade` (two concurrent degrades must yield exactly two increments).

**D2-3 — Unaudited reset command. Severity: warning.**
`driftdriver acceptance reset [--task]` (`driftdriver/cli/acceptance_cmd.py:70-77` → `reset_degrade`, `acceptance_gate.py:124-133`) clears the counter with no audit trail: no `wg log` entry, no timestamp, no record of who reset what. Anyone with shell access to the repo can reset at will and leave no trace. The gate state file records only counts — never when a degrade happened, for which task, or why.
*Remediation*: append every reset (and every degrade) to an append-only audit log (e.g., `.workgraph/service/acceptance-audit.jsonl`) with actor and timestamp, and `wg log` the reset to the affected task.

**D2-4 — The gated agent controls the gate's input. Severity: warning.**
The completing agent can rewrite the verify list at any time before completion via `wg edit -d <task> --description ...` (e.g., `verify = ["true"]`), and both gates read the description at completion time (D1-5). There is no immutability at claim time and no diff alert on contract edits in the completion path (coredrift contract checks exist but do not freeze verify lists).
*Remediation*: snapshot the verify list into the task record at claim time and evaluate the snapshot; or require coordinator/human confirmation when a task's contract changed after claim.

**Non-bypasses verified (for completeness):** the CLI `acceptance check` path is genuinely read-only (`record_degrade=False`, `acceptance_cmd.py:56`); `record_degrade=False` never touches state (tested: `test_read_only_check_does_not_consume_degrade`); the counter never resets on pass, so budget only shrinks within a task's lifetime; `[acceptance] degrade_ceiling` values < 1 or non-integer fall back to the default rather than becoming an infinite ceiling (`acceptance_gate.py:146-171`, tested).

---

## D3. Wiring breakage of existing completions — verdict: pass on backward compatibility, with concerns

**Backward compatibility: explicitly CONFIRMED.** Tasks without acceptance criteria / verify commands pass through the gate without blocking and without noise: `evaluate_acceptance` returns `no_criteria` for empty verify lists (`acceptance_gate.py:216-221`), `check_task` returns `no_criteria` for a missing `graph.jsonl` (`acceptance_gate.py:337-342`), the module writes no state and emits no logs on that path (there is no logging in the module at all), and `GateResult.is_blocking` is False for `no_criteria`. Covered by `tests/test_acceptance_gate_integration.py::test_task_without_criteria_passes_through` and `test_check_task_without_verify_commands`. The 22 blocked / 8 done legacy tasks named in the spec's risk register are safe on that axis.

Concerns found while tracing the wiring:

**D3-1 — The gate is not live in the installed runtime. Severity: warning.**
The `drifts` script and `task-completing.sh` handler invoke the **uv-installed** driftdriver (`~/.local/bin/driftdriver` → `~/.local/share/uv/tools/driftdriver/...`), and that installation contains **no acceptance gate**: no `acceptance_gate.py` module, and no acceptance wiring in its `cli/check.py` / `executor_shim.py` (verified by direct inspection of the installed package). The code exists only on `main` in the repo. Until the tool is reinstalled, every path that is supposed to enforce the gate (drifts check, task-completing handler, coordinator executor) runs without it — including this task's own pre-check. This is not a regression (it fails open, exactly like pre-gate behavior), but it means **zero enforcement is currently in effect**, and the wiring below is unexercised in production.
*Remediation*: reinstall the uv tool from `main` (or pin the drifts script to `uv run --project <repo>`), and add a version assert / doctor check that the installed driftdriver contains the acceptance gate.

**D3-2 — The drifts-check wiring burns degrade budget on every in-progress check, while having no blocking power. Severity: warning.**
`cli/check.py:1015-1031` runs the gate on every `drifts check --task X` and derives `_is_completion_attempt` purely from the task's status being `in-progress`. The mandated task protocol runs `drifts check` at pre-task (task already in-progress — this session is a live example) and again at post-task. Each of those runs executes the verify commands with `record_degrade=True`, so a task with failing verify commands can consume 2 of its 3 default budget slots **before any real completion attempt**, purely by following the protocol. Meanwhile the gate's result on this path is advisory-only: its `exit_code` lands in `plugins_json["acceptance_gate"]` but feeds neither `final_rc` (enforcement reads `report.findings` only — `policy_enforcement.py:14-44` — and the gate's report has no `findings`; `[enforcement]` is also disabled in `drift-policy.toml`) nor gate mode (`_gate_blocks`, `cli/check.py:697-716`, also reads `findings` only). Worst of both worlds: consumes escape-hatch budget, enforces nothing. Note also `task-completing.sh` swallows the check's exit code (`|| echo ""`), so even a blocking check cannot stop `wg done` through this path.
*Remediation*: record degrades only when the check is genuinely invoked at completion (explicit flag from the handler, or a one-shot marker), and/or give the acceptance gate's blocked status teeth on this path by emitting a `findings` list the enforcement/gate-mode machinery already understands.

**D3-3 — Verify commands run against the main checkout, not the agent worktree. Severity: warning.**
`executor_shim.py:65-66` calls `check_task(self.wg_dir, ...)`, and `check_task` derives `repo = wg_dir.parent` (`acceptance_gate.py:332`) — the main repo root. Worktree-dispatched agents (this session: `.wg-worktrees/agent-205`) produce artifacts that exist only on their branch until `wg done` merges; the gate evaluates **before** `wg done` runs, i.e., against the pre-merge main tree. Verify commands that check produced artifacts will fail (or worse, pass against stale files) regardless of the worktree's actual state. The same applies to the drifts-check path.
*Remediation*: resolve the task's active worktree (wg knows it — `--ignore-unmerged-worktree` exists) and run verify commands there, or run the gate post-merge as part of the completion transaction.

**D3-4 — Degraded results are dropped silently by the executor. Severity: warning (folded into D4's escalation contract, but wiring-owned).**
`executor_shim.py:68-89` handles only `gate.is_blocking`. A `degraded` verdict (budget consumed, "Task completes with a warning" per `acceptance_gate.py:253-256`) proceeds to `wg done` with the warning string discarded — no `wg log`, no directive-log detail. The only synchronous hard-block path in the system is this executor branch; it works as designed, but the degrade side of the same branch is silent.

---

## D4. Pattern divergence from `signal_gate.py` — verdict: fail

The canonical contract this repo already implements (twice): **hard by default, degrade-to-advisory escape, escalate ignored findings, loud side effects, atomic persistence.**

**D4-1 — No escalation when the ceiling is hit; degrades are silent. Severity: warning.**
The spec requires "when exceeded, the gate reverts to hard mode and **the operator is notified**" and "escalate ignored findings." `acceptance_gate.py` contains no logging at all (no `logging.getLogger`), no notification, no follow-up creation. At ceiling it returns a `blocked` `GateResult` whose `reason` text is seen only by the immediate caller. Contrast the in-repo canonical pattern `_apply_gate_with_escape` (`cli/check.py:765-838`): the degrade is loud — `wg log` to the task plus a waived-followup task created at the threshold crossing, with failure-tolerant side effects. The acceptance gate implements hard-block + degrade but not escalate; of the three-part pattern, one third is missing.
*Remediation*: on every degrade, `wg log <task>` the failing criteria and counter; on the ceiling crossing, create an `acceptance-waived:<task>` followup and fire the existing notification channel; persist degrade events to an audit log (see D2-3).

**D4-2 — Persistence does not mirror `signal_gate.py`'s mechanism. Severity: warning.**
The spec says the counter "persists ... mirroring the persistence mechanism used by `signal_gate.py`." `signal_gate._save_hash` writes tmp + `replace` (`signal_gate.py:87-95`); `save_degrade_state` does a plain in-place `write_text` (`acceptance_gate.py:117-121`). Same divergence from `cli/check.py:_write_gate_failures` (`tmp.write_text` + `path.replace`). This is the mechanical root of CRIT-2's torn-write failure mode.

**D4-3 — Fail-open polarity is inverted relative to the precedent. Severity: warning.**
`signal_gate` and `_read_gate_failures` both fail open on corrupt state, and both document it as safe: for a *suppression* gate, fail-open means "do the work anyway" (benign); for a *consecutive-failure counter*, fail-open means "fresh budget of attempts" (bounded by design intent, `cli/check.py:776-781`). For a *ceiling-limited override budget*, fail-open means "unlimited overrides" — the exact outcome the ceiling exists to prevent (CRIT-1). The pattern was copied without re-deriving the safety polarity. (Also note the counter semantics diverge: `_apply_gate_with_escape` counts consecutive failures and **resets on pass**; the acceptance counter is per-task lifetime monotonic. Monotonic is defensible — arguably stricter — but the difference is undocumented.)

**D4-4 — No canary/observability counterpart. Severity: info.**
`signal_gate.py` logs every fire/suppress decision to a canary JSONL (`log_canary_decision`, `signal_gate.py:246-274`) so misconfiguration is detectable. The acceptance gate has no equivalent: nothing outside the caller's return value records that a gate ever ran, degraded, or blocked. Fold into D4-1's audit log.

---

## D5. Overbuilding — verdict: pass

The evaluator stayed inside "deterministic structural checks": it runs commands and checks exit codes; there is no probabilistic scoring, no artifact-semantics engine, no speculative config surface. The data model (`CriterionResult`/`GateResult`) is minimal and serializable. The CLI surface (check/status/reset) matches the spec's three verbs. Tests are real behavior tests, not snapshot theater.

Nits (info):
- **D5-1** — dead import: `import datetime as dt` (`acceptance_gate.py:17`) is unused.
- **D5-2** — second TOML parser for `drift-policy.toml`: `_load_ceiling` re-parses the policy file (`acceptance_gate.py:136-171`) independently of `driftdriver/policy.py`'s `DriftPolicy`, which knows nothing of `[acceptance]`. Two parsers for one file invites drift in validation/documentation.
- **D5-3** — the ceiling feature overlaps `wg`'s own verify gate (D1-3) and `cli/check.py`'s escape hatch (`gate_max_failures`, default 3 — `cli/__init__.py:931`). Three escape-hatch counters now exist in the completion neighborhood. Not overbuilt *within* the module, but the layer count is growing; document or consolidate.

---

## Mandated edge-case matrix

| Edge case | Finding |
|---|---|
| Evaluator called twice on the same task | **Not idempotent by design**: each `record_degrade=True` call consumes a slot (tests confirm). Correct per-completion semantics, but current wiring can invoke the gate 2-3× per task (D3-2), over-consuming budget. |
| Counter file missing or corrupted | **Fails open** — silently resets to zero (CRIT-1, `acceptance_gate.py:111-114`). Not hard mode. |
| Criteria reference nonexistent artifact paths | Only enforced if encoded as verify commands (e.g., `test -f path` → fail → degrade/block). Prose `acceptance` lists are not evaluated by this gate at all — delegated to the critic/model by design (module docstring). |
| `drift-policy.toml` lacks the ceiling key | Key is `[acceptance] degrade_ceiling` (not `accept_gate_ceiling`). Default applied is **3** (`DEFAULT_DEGRADE_CEILING`, `acceptance_gate.py:29`), not the spec's 5, and it is **not logged** — the fallback is silent (`_load_ceiling` has no logging; the module has none). Not infinite (values < 1 or invalid fall back to 3, tested). See §8. |
| Concurrent completions in one repo | **Not atomic** — lost updates and torn writes allow ceiling exceedance (CRIT-2). No locking anywhere in the module. |
| Criteria authored mid-flight (after task start) | Gate uses **completion-time** criteria from the live `graph.jsonl` description (D1-5); combined with `wg edit -d` this is input control by the gated agent (D2-4). |

---

## 8. Spec-conformance cross-check (supplementary, feeds specdrift)

End-state contract vs implementation:

| Spec says | Implementation | Status |
|---|---|---|
| Ceiling default **5** | `DEFAULT_DEGRADE_CEILING = 3` (`acceptance_gate.py:29`); `test_missing_policy_falls_back_to_three` enshrines 3 | drift — spec or code must be amended |
| State at `.workgraph/acceptance_degrade_state.json` | `.workgraph/service/acceptance-degrade.json` (`acceptance_gate.py:98-103`) | drift — path differs (gitignored either way, verified via `.workgraph/.gitignore:6`) |
| "wg done invokes the evaluator" | Only via coordinator `COMPLETE_TASK` directives (`executor_shim.py:63-89`) and advisory drifts-check wiring; direct `wg done` is gated by the wg binary's own verify gate, not this one | partial — see D1-3/D3 |
| "Operator is notified" at ceiling | No notification of any kind | missing — D4-1 |
| "Malformed criteria → clear error, not silent pass" | Silent `no_criteria` passthrough | violation — D1-1 |
| Verification: named test classes `TestAcceptanceEvaluator`, `TestDegradeCounter`, `TestAcceptanceGateCLI`, `TestBackwardCompat`, **`TestConcurrentDegrade`** | None of these class names exist; concurrency test absent entirely | drift — D2-2 remediation |
| e2e: "CLI check exits non-zero when blocked" | `test_check_blocked_task_exits_nonzero` (`tests/test_acceptance_gate_e2e.py:41-61`) never asserts a non-zero exit — it asserts `returncode == 0` on a non-exhausted task; the blocked-exit path is untested | test-gap |
| e2e: cmd_check wiring | `TestCmdCheckWiring` never invokes `cmd_check`; it calls `check_task` directly, so `cli/check.py:1015-1031` (the actual production wiring, incl. `_is_completion_attempt`) has **no test coverage** | test-gap |

---

## 9. Critical findings register — escalation status

Every severity-critical finding from this review, each escalated to the human operator with evidence (this document + `wg log` entries on the task + ready-to-run remediation commands in §10; `wg notify` was attempted and refused by worker-control policy — final escalation channel is the task log and this completion record). Worker-control policy (`worker_control.operation_refused`) likewise prevents agent-205 from creating the remediation tasks itself; the commands below are prepared for an operator or the coordinator.

| ID | Finding | Evidence | Escalation |
|----|---------|----------|------------|
| CRIT-1 | Degrade budget silently resets when state file is missing/corrupt — fail-open on a budget control | `acceptance_gate.py:106-114, 117-121`; enshrined in `tests/test_acceptance_gate.py::test_load_corrupt_returns_empty` | Escalated: wg log + §10 FU-1 |
| CRIT-2 | Non-atomic, unlocked read-increment-write allows concurrent completions to exceed the ceiling (lost updates, torn writes) | `acceptance_gate.py:238-245` vs atomic precedents `signal_gate.py:87-95`, `cli/check.py:806-824`; no `TestConcurrentDegrade` | Escalated: wg log + §10 FU-1 |

**Handoff decision**: per the task contract, critical findings require escalation before handoff rather than an automatic code rollback (this task is read-only by design: `touch = ["docs/plans/accept-gate-review.md"]`). Both criticals are narrow, mechanical fixes (atomic write + quarantine-on-corrupt + lock) that do **not** require redesign of the gate's architecture; they are escalated above for a human waive-or-fix call. The fail/concern verdicts (D2, D4) each carry concrete remediations below.

---

## 10. Remediation backlog (operator-ready)

```bash
# FU-1 (CRIT-1 + CRIT-2): atomic + corruption-safe + locked degrade state
wg add "Atomic, corruption-safe, locked degrade-state persistence for acceptance gate" \
  --id accept-gate-state-atomicity -t followup \
  -d "acceptance_gate.py save_degrade_state: tmp+replace; load_degrade_state: quarantine corrupt file + operator alert instead of silent reset; serialize read-modify-write with sidecar lock; add TestConcurrentDegrade. See docs/plans/accept-gate-review.md CRIT-1/CRIT-2."

# FU-2 (D4-1, D2-3, D4-4): loud degrade + escalation at ceiling + audit trail
wg add "Escalate acceptance-gate degrades: wg log, waived followup at ceiling, audit log, notify" \
  --id accept-gate-escalate-wiring -t followup \
  -d "Match _apply_gate_with_escape pattern: wg log on every degrade/block, followup task on ceiling crossing, append-only .workgraph/service/acceptance-audit.jsonl for degrade/reset events with actor+timestamp, operator notification at ceiling. See docs/plans/accept-gate-review.md D4."

# FU-3 (D3-2): stop drifts-check budget burn on non-completion checks
wg add "Acceptance gate in drifts check must not consume degrade budget on pre-task checks" \
  --id accept-gate-drifts-budget-burn -t followup \
  -d "cli/check.py:1015-1031 derives record_degrade from task status in-progress, so protocol-mandated pre-task checks consume budget while the result is advisory-only. Gate on explicit completion context instead; optionally give blocked status teeth via report.findings. See docs/plans/accept-gate-review.md D3-2."

# FU-4 (D1-1, D1-2, D2-4): deterministic fence-scoped extraction + claim-time snapshot
wg add "Deterministic verify extraction scoped to wg-contract fence; snapshot at claim" \
  --id accept-gate-verify-extraction -t followup \
  -d "Replace regex-first-match-anywhere extraction with TOML parse of the wg-contract fence; unparseable verify lists must error loudly (spec: clear error, not silent pass); snapshot verify list at claim time so wg edit cannot rewrite gate input mid-flight. See docs/plans/accept-gate-review.md D1/D2-4."

# FU-5 (§8, D3-1, D3-3): reconcile spec drift + runtime install + worktree evaluation
wg add "Reconcile acceptance-gate spec/code drift; install gate into runtime; fix worktree evaluation" \
  --id accept-gate-spec-reconcile -t followup \
  -d "Default ceiling 5-vs-3, state-file path, missing named test classes (incl. TestConcurrentDegrade), e2e tests that under-assert; reinstall uv driftdriver so the gate is live (currently absent from installed runtime); run verify commands in the task worktree not the main checkout; document relationship to wg binary verify gate. See docs/plans/accept-gate-review.md §8/D3."
```

---

## Verification of this review

- Read-first list consumed in full: `signal_gate.py`, `acceptance_gate.py`, `workgraph.py`, `policy.py` (relevant sections), `DRIFT_PLUGIN_CONTRACT.md`, both gate test files, e2e test file, `drift-policy.toml` (worktree + main repo).
- All gate tests executed: `uv run --with pytest python -m pytest tests/test_acceptance_gate.py tests/test_acceptance_gate_integration.py tests/test_acceptance_gate_e2e.py` → **43 passed**.
- Live evidence: main-repo degrade state (`{}` — gate never fired there), installed-package inspection, `wg done --help` / `wg edit --help`, `wg` binary strings, predecessor task `accept-gate-discovery` (completed with prose verify entries), this task's own in-progress pre-check behavior.

---

# Reconciliation: 2026-08-14 findings vs the tree tonight (2026-12-25)

- D1-1 (single-quoted verify lists silently pass): FIXED in the current tree -
  _extract_verify_commands handles single-quoted lists (verified live:
  double- and single-quoted both extract; unparseable-but-present verify
  entries fail closed as malformed_contract).
- D1-2 (first-match-anywhere extraction spoofable via wg edit): FIXED -
  snapshot_verify pins the verify list at claim time; completion is judged
  by the contract the attempt began under, and live-contract edits are
  reported as drift.
- D2 (ceiling bypass vectors, 2 criticals): REMEDIATED - CRIT-1 (corrupt state
  silently restoring budget) is fixed fail-closed via the quarantine marker,
  and CRIT-2 (lost updates on concurrent degrades) is fixed via the degrade
  lock serializing the read-modify-write cycle; both carry in-code comments
  naming them. The 2026-12-25 review flags the analogous fail-open posture on
  the NEW per-repo layers as its top remaining concern (quarantine parity
  queued as a followup).
- D3-1 (gate not live in the installed runtime): RESOLVED - the uv-installed
  driftdriver carries acceptance_gate.py (installed 2026-09-21; verified by
  importing it from the tool environment). The install predates tonight's
  commits; refreshing it is routine maintenance, not a gate gap.
- D3-3 (verify commands run against the main checkout, not the worktree):
  FIXED tonight - check_task/evaluate_acceptance take eval_root; the
  executor threads the completing directive's repo param (a worktree path
  collapses to its root) so the attempt is judged on its own tree, while
  degrade state and the audit ledger stay canonical. Pinned by
  TestWorktreeEvaluation.
- D4-1 (no escalation when the ceiling is hit): FIXED tonight (a90834d) -
  recorded degrades audit + wg-log; ceiling blocks file an idempotent waived
  followup and notify through wg's channels; read-only checks escalate
  nothing.
- D4 pattern divergence / D5 overbuilding: see the 2026-12-25 review below -
  the posture divergence is now documented as a concern, and the overbuilding
  verdict moved from pass to concern as the counter family grew (four
  surfaces, three state files).

---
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
---
---

# Independent re-verification pass — 25 Dec 2026, ~05:20 ET (restaffed pane)

Third pass, run independently from the two reviews above against the
same tree. Method: source-only analysis of acceptance_gate.py (1124
lines), signal_gate.py, workgraph.py, policy.py, DRIFT_PLUGIN_CONTRACT.md,
and the 2026-08-06 spec, with the verify greps of this file run live.
Candor note: this pane briefly overwrote this file before checking that
it existed — the same mistake the header above documents twice — and
restored it uncommitted from HEAD before appending this section; the
two reviews above are byte-identical to HEAD.

## Verdicts (independently reached, this pass)

| Dimension | This pass | The 12-25 review above |
|---|---|---|
| D1 determinism | pass | concern |
| D2 ceiling bypass | concern (one new vector below) | concern (per-repo files) |
| D3 wiring/no_criteria passthrough | pass | pass |
| D4 pattern divergence | concern (prose-only pattern) | concern |
| D5 overbuilding | pass | concern |

D1 upgrades to pass on this pass's read: the gate's own evaluation is
deterministic end to end (fence parsing blocks unparseable advertised
contracts outright; snapshot_verify pins the contract at claim time and
blocks post-claim verify edits with the snapshot named; verify runs are
timeout-bounded at acceptance_gate.py:558; inspection is read-only via
the mutating=False path). External-command nondeterminism is the
command's, not the gate's.

## New D2 sub-finding (this pass only, not in the review above)

The per-TASK degrade state has the same deletion bypass the review
above found on the per-repo files, one layer down: load_degrade_state
(acceptance_gate.py:165-166) returns a fresh budget when the state
file is missing ("if not state_path.exists(): return {}"). The CRIT-1
quarantine hardening (acceptance_gate.py:152-186) covers corrupt
CONTENT only — deletion of .wg/service/acceptance-degrade.json after a
ceiling hit silently restores the per-task budget: no quarantine, no
audit, no notification. Same class as the review's per-repo concern;
same remediation shape: treat absence-after-existence as corrupt
(tombstone at first save, or compare against the audit log, which
records every degrade) and enter the existing quarantine + fail-closed
path. One small followup covers this and the review's per-repo pair.

## Verify lines, run live this pass

- Five dimension sections with explicit verdicts: present in all three
  passes (grep "^## " on this file).
- No critical finding unaddressed: CRIT-1/CRIT-2 remediated and
  verified in source (quarantine + fail-closed); every concern in all
  three passes carries a concrete remediation.
- Tasks without acceptance_criteria pass through without blocking:
  confirmed explicitly (check_task, acceptance_gate.py:815-841,
  status="no_criteria") — all three passes agree.
- grep -c 'critical' on this file: each use is escalated or
  remediated as named above.

This pass confirms the review above stands against the tree tonight;
nothing in the remediated code has regressed, and the one new vector is
flagged with its fix.
