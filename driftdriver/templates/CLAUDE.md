# Pi harness agents — CLAUDE.md binding surface (driftdriver)

Same binding as templates/AGENTS.md (that file is canonical); this
surface exists so a Claude Code facade over the same materialized
worktree reads one consistent contract.

- Model assignment is provider-qualified (provider/id) in every value;
  tiers and prohibitions come from route-policy.toml; ollama-prefixed
  models are prohibited for dispatch; premium needs an escalation
  reason.
- Agency fallback: preserve the model assignment, record the receipt
  via wg log, never arm speedriftd; unsafe fallbacks stop and log the
  blocker.
- State-dependent tasks: package (declared context is not live access),
  route (question routes and answer contracts; action refs are not
  permissions), protected messaging (outside sends are gated — defer).
- Pre and post drift checks bracket every task; findings become scoped
  Workgraph follow-ups, never chat-only remarks.
