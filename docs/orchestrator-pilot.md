# Orchestrator pilot report

> **Status: historical (pre-alpha).** The owner deferred automated delegation
> for v0.1.0-alpha; it is not a release gate. [ROADMAP.md](../ROADMAP.md) is
> the current source of truth.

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

## Automated delegation (deferred)

**Automated delegation is not implemented; it is deferred by the owner for
this alpha** (the pilot needed permission grants that were not approved at
the time). At the time of the pilot, the worker environment required
explicit permission grants (provider, tool, and integration allowances) that
were not approved in the target deployment, so the orchestrator could not
hand off execution to a worker session automatically. Those grants remain a
prerequisite if the deferred work is resumed. Local sandbox constraints
(read-only state stores in the pilot's isolated profile) also complicated
unattended runs.

Consequences for the alpha:

- No adapter implements the [`Worker` contract](../acc/providers.py).
- A local operator records handoffs manually in the ledger while automated
  delegation is deferred (see the
  [synthetic walkthrough](../examples/workflow.md)).

## Release review

Independent review of release changes follows the
[Independent review policy](../CONTRIBUTING.md#independent-review-policy);
ledger `review` events are operator-supplied bookkeeping and never count as
that review, and no session references should be inferred from actor labels.

## Evidence handling

Pilot artifacts (policy snapshots, session logs, build hashes, and the
synthetic workspace) are operator-private and kept outside public release
archives under the ignored `data/` directory. Only the reported outcome above
is documented. The ledger stores the auditable event trail (approvals,
claims, reviews, corrections) without worker conversation content, in line
with the [security policy](../SECURITY.md).

## Status

Pilot: reported complete with the results above (operator-supplied evidence).
Automated delegation: not implemented; deferred by the owner for this alpha.
Manual handoff flow: supported by the CLI today. Release review: independent
review of the actual code and tests under the
[Independent review policy](../CONTRIBUTING.md#independent-review-policy); a
pull request is not required.
