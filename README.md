# Ingeniator AI Command Center (ACC)

**One command center. Multiple AI agents. Human control.**

[![Release](https://img.shields.io/badge/release-v0.1.0--alpha-2563eb)](https://github.com/hishamelmasry/ingeniator-ai-command-center/releases/tag/v0.1.0-alpha) [![License](https://img.shields.io/badge/license-Apache--2.0-2563eb)](LICENSE) ![Python](https://img.shields.io/badge/Python-3.12-2563eb) ![Local first](https://img.shields.io/badge/local--first-SQLite-2563eb) ![Human in the loop](https://img.shields.io/badge/human--in--the--loop-approval-2563eb)

[![Python tests](https://github.com/hishamelmasry/ingeniator-ai-command-center/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/hishamelmasry/ingeniator-ai-command-center/actions/workflows/tests.yml)

**Open-source AI agent coordination and governance for developers and small teams.**

Manage tasks, human approval gates, independent code review records, audit events and engineering memory in a local SQLite ledger — without relying on a specific AI provider.

[Quick start](#quick-start) · [Architecture](docs/architecture.md) · [Security](SECURITY.md) · [Roadmap](ROADMAP.md) · [Ingeniator AI](https://ingeniatorai.com)

ACC is a local-first task ledger and engineering memory for orchestrating AI
coding agents with explicit human approval gates. It records the full task
lifecycle (creation, planning, approval, execution claims, review, correction,
acceptance) in an append-only audit trail, and keeps structured engineering
memory (decisions, milestones, blockers) linked to tasks. It is a bookkeeping
and audit system only: it never launches agents and contains no network,
subprocess, or provider code.

**Status: v0.1.0-alpha, owner-approved source-only scope.**
The owner approved public distribution on GitHub under Apache-2.0 through
GitHub's standard source archives. The custom release builder and the
earlier local candidates are development artifacts. Automated delegation
is deferred for this alpha. See the [release roadmap](ROADMAP.md) for
test evidence and publication status.

## How ACC fits into an AI coding workflow

```mermaid
flowchart TD
    O["Human operator"] --> A["Plan and approve task"]
    A --> W["Implementation agent · run externally"]
    W --> R["Independent reviewer · run externally"]
    R -->|Corrections required| A
    R -->|Approved| C["Record completion"]
    A -.-> L["ACC · local SQLite ledger"]
    W -.-> L
    R -.-> L
    C -.-> L
    L --> M["Task history and engineering memory"]
    classDef blue fill:#2563eb,stroke:#1d4ed8,color:#fff
    class O,A,C,L blue
```

The arrows show the operator-managed workflow, not automated agent execution. ACC records the handoffs; agents and reviewers run separately.

## Implemented functionality

- Persistent task registry (SQLite, WAL, single-transaction mutations) with a
  strict state machine: CREATED -> PLANNED -> AWAITING_APPROVAL -> APPROVED ->
  RUNNING -> AWAITING_REVIEW -> COMPLETED (plus FAILED, REVISION_REQUIRED,
  CANCELLED).
- Single-execution claims: one active claim per task, fresh claim tokens
  required (SHA-256 digests stored, tokens never persisted in clear), stale
  workers rejected, manual crash recovery with operator confirmation.
- Ledger-level approval and review separation rules (the assigned agent
  label cannot approve or reject its own task; the claiming agent label
  cannot record its own review). These are bookkeeping rules over
  operator-supplied labels, not authenticated independence — see the
  security model below.
- Dependency enforcement (cycle checks, no start before dependencies are
  COMPLETED) and atomic batch task registration with a linked plan record
  (both through the Python API; no CLI command yet).
- Engineering memory: structured JSON records (decision, milestone,
  test_summary, review_finding, git_baseline, agent_capability, blocker,
  deferred_work), linkable to tasks from the CLI (`--task`), with bounded
  size/depth, task/project consistency with inheritance for linked
  records, and fail-closed secret screening.
- Heuristic sensitive-data scanner used by the ledger and during source verification.
- Append-only audit events (enforced by SQLite triggers) and a project
  status summary.
- Operator CLI (`python -m acc.tasks`): init, task-create, task-list,
  task-show, task-status, approve, reject, review, claim, release, recover,
  decision-register, blocker-register, blocker-list, status-summary,
  transitions — local bookkeeping only; it never launches agents. See the
  [synthetic walkthrough](examples/workflow.md).

## Distribution (source-only)

The public distribution is the source tree itself via GitHub's standard
source archive; there is no packaging tool. The public source contains
exactly the files in the reviewed [public-files.txt](public-files.txt)
allowlist. Excluded from the public source: the discontinued custom release
builder (`tools/`) and its dedicated tests, the development release
manifest (`release-files.txt`), private ledger databases and logs, git
bundles, pilot artifacts, credentials, and all other development artifacts
— all of which remain only in the development repository.

## Planned features (NOT implemented in this alpha)

- Automated orchestrator-to-worker delegation — not implemented; deferred by
  the owner for this alpha (see the [roadmap](ROADMAP.md)). The
  [provider-neutral worker contract](acc/providers.py) is a typed interface
  only; no adapter exists and the package cannot launch agents.
- Codex-to-GLM automated runs under the historical [P2 proposal](P2.md) —
  not implemented; deferred by the owner for this alpha (see the
  [pilot report](docs/orchestrator-pilot.md)).
- Published benchmarks.

## Requirements and installation

Minimum Python 3.12. Standard library only; no third-party dependencies, no
installation step beyond cloning. See [docs/installation.md](docs/installation.md).

- Tagged alpha (`v0.1.0-alpha`): at release, tested only with CPython 3.12.10
  on Windows 11, where all 142 of its tests passed
  ([release notes](https://github.com/hishamelmasry/ingeniator-ai-command-center/releases/tag/v0.1.0-alpha)).
- Main branch: commit `d785624` passed Python 3.12 CI on Windows (154 tests
  passed) and Ubuntu (152 passed, 2 Windows-specific tests skipped) in
  [run 49666496892](https://github.com/hishamelmasry/ingeniator-ai-command-center/actions/runs/49666496892).

Other Python versions and macOS remain untested.

## Quick start

Run from the repository root:

    python -m acc.tasks --help
    python -m acc.tasks init
    python -B -m unittest discover -s tests -t .

Follow the [synthetic walkthrough](examples/workflow.md) for the full task
lifecycle, including recording a decision linked to a task.

## Documentation

- [Installation instructions](docs/installation.md)
- [Architecture and trust boundaries](docs/architecture.md)
- [Orchestrator pilot report (historical)](docs/orchestrator-pilot.md)
- [Security policy](SECURITY.md)
- [Contributing guide](CONTRIBUTING.md)
- [Release roadmap](ROADMAP.md)
- [Delegation trial proposal (historical, deferred)](P2.md)

## Security model (summary)

Only a trusted local operator should have write access to the ledger and run
its commands. Actor names are operator-supplied attribution labels, not
authenticated identities: approval and review events recorded through the
CLI by the same operator environment are operator bookkeeping and never
constitute independent multi-party review. Independent review of release
changes follows the
[Independent review policy](CONTRIBUTING.md#independent-review-policy);
ledger review events never count as that review. Claim tokens are hashed
before storage and must be supplied over a private stdin stream. The
sensitive-data scanner is heuristic defense in depth, not proof of absence. See
[SECURITY.md](SECURITY.md) and [docs/architecture.md](docs/architecture.md).

## License

[Apache License 2.0](LICENSE).
