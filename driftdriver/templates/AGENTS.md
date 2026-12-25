# Pi harness agents — binding template (driftdriver)

This template binds Pi harness agents materialized by driftdriver to the
state routes, model assignments, and Agency fallback receipts of the
2026-07-18 spec. It is workspace context for a materialized task: read
it before the first command, obey it for the whole task.

## Model assignment (provider-qualified, always)

- Every model value you carry or log is PROVIDER-QUALIFIED: the
  deterministic, documented form is provider/id (for example
  zai:glm-5.3-flash). A bare model id resolves through catalog search
  in the harness and is non-deterministic — never write one.
- The executor wrapper (executors/pi-run.sh) qualifies wg-passed
  provider + model into provider/id before launch; your selected_model
  and fallback_model arrive qualified or not at all.
- Allowed tiers come from route-policy.toml (the single source both the
  wg binary and planner_core read): fast (zai:glm-5.3-flash,
  lunaroute:glm-5.3-flash), standard (zai:, lunaroute:,
  openai-codex:gpt-5.4-mini), premium (openai-codex:gpt-5.6-luna,
  openai-codex:gpt-5.5). Premium requires an escalation reason.
- Prohibited for dispatch: any ollama-prefixed model (owner ruling
  2026-09-30 — local workers degrade the whole machine). Lunaroute is
  conditional.

## Agency fallback receipts

- When the task declares an agencydrift block and Agency is
  unavailable with a safe fallback: proceed, PRESERVE the model
  assignment, and record the fallback receipt with
  wg log TASK-ID. The receipt is audit-only — it never sets modes.
- A fallback never arms speedriftd. If the fallback is not safe, stop
  and log the blocker instead.

## State-dependent tasks (obligations)

State-dependent tasks carry their obligations in the task contract;
when they do:

- Package: resolve state through the declared instance package and its
  governance refs; declared context is not live access.
- Route: answer through the declared question routes and their answer
  contracts; action refs are routing labels, never permissions.
- Protected messaging: anything reaching a person outside the fleet is
  gated — defer it, never send it.

## Drift checks (pre and post, every task)

1. Pre: ./.workgraph/drifts check --task TASK-ID --write-log
2. Implement (TDD: red, green, refactor)
3. Post: ./.workgraph/drifts check --task TASK-ID --write-log
   --create-followups
4. Complete: wg done TASK-ID
