# Orchestrator pilot report

## Purpose

The pilot (proposal in [P2.md](../P2.md)) exercised the full ACC task
lifecycle — implementation, review, correction, and acceptance — on a single
synthetic task driven by the orchestrator, with a strict isolation envelope
around the worker: a disposable OS-isolated workspace containing only the task
file, a fresh session, deny-by-default tool and provider policies, a fixed
deadline, and verification of the change by independent review rather than
exit codes alone.

## Reported results (operator-supplied evidence)

The results below are evidence reported by the operator who ran the pilot;
this repository documents the reported outcome and does not independently
verify the pilot run:

- **Pilot tests: 13 of 13 passed (reported).**
- **Correction rounds: two (reported).** Findings from each round were fixed
  and re-reviewed (reported). The pilot ran in its own isolated environment;
  its correction rounds are NOT recorded in this repository's ledger — the
  ledger carries only this repository's own task history.
- **Remaining P0/P1/P2 findings: zero (reported).**
- The pilot ran the intended lifecycle gates: human-approved synthetic task,
  evidence checks (terminal success, provider and model evidence, tool
  results, file diff), Python AST inspection of the change without executing
  worker code, and a distinct read-only reviewer verifying the same diff.

## Blocker: automatic delegation

**Automated delegation is not implemented and remains blocked by permission
requirements.** The worker environment requires explicit permission grants
(provider, tool, and integration allowances) that are not yet approved in the
target deployment; until those are pinned, the orchestrator cannot hand off
execution to a worker session automatically. Local sandbox constraints
(read-only state stores in the pilot's isolated profile) also complicated
unattended runs.

Consequences for the alpha:

- No adapter implements the [`Worker` contract](../acc/providers.py).
- A local operator can record a manual handoff in the ledger while the
  automated integration is developed (see the
  [synthetic walkthrough](../examples/workflow.md)).
- The public release gate in the [roadmap](../ROADMAP.md) stays closed until
  automated delegation passes under the P2.md rules.

## Native pull-request review requirement

Release changes — code, documentation, and release candidates — must be
reviewed and approved through the native pull-request review process by a
reviewer independent of the implementer (for example, a pull request opened by
the implementation agent and reviewed by the independent auditor). Ledger
`review` events are operator-supplied bookkeeping: a review recorded through
the CLI by the same operator environment never satisfies this requirement,
and no session references should be inferred from actor labels. The
independent audits that rejected the v0.1.0-alpha and v0.1.0-alpha.2
candidates are examples of the required review; their findings are
recorded in the ledger as `review_finding` records.

## Evidence handling

Pilot artifacts (policy snapshots, session logs, build hashes, and the
synthetic workspace) are operator-private and kept outside public release
archives under the ignored `data/` directory. Only the reported outcome above
is documented. The ledger stores the auditable event trail (approvals,
claims, reviews, corrections) without worker conversation content, in line
with the [security policy](../SECURITY.md).

## Status

Pilot: reported complete with the results above (operator-supplied evidence).
Automated delegation: not implemented, blocked by permission requirements.
Manual handoff flow: supported by the CLI today. Release review: native
pull-request review by an independent party required before any public
release.
