# Architecture and trust boundaries

## Overview

ACC has one small core with a deliberately narrow surface: a SQLite-backed
task registry, a structured engineering-memory store on the same database, a
sensitive-data scanner, and an operator CLI. There is no server, no network
code, no subprocess use, and no provider integration in this package.

    +---------------------------------------------+
    |  Operator CLI (python -m acc.tasks)         |
    |  task-create/list/show/status | approve |   |
    |  reject | review | claim | release |        |
    |  recover | transitions                      |
    |  decision-register | blocker-register |     |
    |  blocker-list | status-summary | init       |
    +----------------------+----------------------+
                           |
    +----------------------v----------------------+
    |  acc.tasks.registry.TaskStore               |
    |  state machine, claims, dependencies,      |
    |  approvals/reviews, atomic batch plans      |
    +----------------------+----------------------+
                           |
    +------------+----------v-----------+------------+
    | memory.py  |  database.py         |  policy.py  |
    | MemoryStore|  SQLite layer,       |  sensitivity |
    | records    |  schema, append-only |  screening  |
    |            |  events, path checks |  patterns  |
    +------------+---------------------+-------------+

`acc/providers.py` defines a provider-neutral worker contract
(`WorkRequest`, `WorkResult`, `Worker` protocol). It is a typed interface for
future adapters only; nothing imports it and nothing implements it.

## Data model

- `tasks` — one row per task with status, priority, sensitivity, assignment,
  review flag, and parent reference. Status is constrained at the schema level.
- `task_dependencies` — edges with a cycle check at write time; frozen once the
  task leaves CREATED/PLANNED.
- `task_claims` — execution claims; a partial unique index enforces ONE active
  claim per task; tokens are stored as SHA-256 digests only.
- `memory_records` — structured JSON bodies (bounded to 64 KiB, nesting depth
  32) in eight fixed categories, optionally linked to a task.
- `events` — append-only audit trail; UPDATE and DELETE are rejected by
  SQLite triggers.

Every lifecycle mutation (validation, dependency and claim checks, status
update, claim release, audit insert) happens inside one BEGIN IMMEDIATE
transaction, so validation and update cannot race.

## State machine

Transitions not listed are invalid; the gated transitions (marked "only")
must go through their dedicated audited commands. `python -m acc.tasks
transitions` lists the same transitions, naming the command for each gated
one.

    CREATED           -> PLANNED | CANCELLED
    PLANNED           -> AWAITING_APPROVAL | CANCELLED
    AWAITING_APPROVAL -> APPROVED (approve_task only)
                       | PLANNED (reject_task only; records approval_rejected)
    APPROVED          -> RUNNING (claim_task only) | CANCELLED
    RUNNING           -> AWAITING_REVIEW | COMPLETED | FAILED | CANCELLED
                       | APPROVED (release_claim or recover_abandoned_claim only)
    AWAITING_REVIEW   -> COMPLETED | REVISION_REQUIRED (record_review only)
    REVISION_REQUIRED -> PLANNED | CANCELLED
    FAILED            -> PLANNED | CANCELLED
    COMPLETED, CANCELLED -> terminal

## Execution claims

- A claim is a token; only its SHA-256 digest is stored. Tokens are supplied
  over a private stdin stream and are never echoed.
- Any worker-controlled transition out of RUNNING (including submission for
  review) requires the ACTIVE claim token; released, stale, or unrelated
  tokens are rejected.
- One active claim per task is enforced by a partial unique index, preventing
  duplicate or concurrent execution.
- The approver cannot claim the task; the claiming agent cannot review it;
  the assigned agent cannot approve or reject it. These are bookkeeping-level
  separation rules (see the trust model below).
- There is no automatic expiry and no distributed lease. Crash recovery
  (`recover_abandoned_claim`) is manual: the operator confirms the previous
  executor has stopped and gives a reason; the old claim is released and a NEW
  claim with a NEW token is required.

## Engineering memory

Records are strictly validated JSON objects (no raw conversation storage,
no non-finite numbers, string keys only, bounded size and depth). Bodies whose
field names look credential-bearing (e.g. a key that normalizes to a marker
such as an API-key or passphrase word) are rejected regardless of value.
Records can be linked to tasks (`decision-register --task ...`) and are
displayed by `task-show`, so each task carries its decisions and blockers.
A record linked to a task inherits the task's project when it declares
none; a conflicting explicit project is rejected (enforced at write time).

## Security layers

- Fail-closed secret screening (`acc/policy.py`) runs on every text and
  identifier field ACC stores (task and project identifiers, titles, agent
  and actor labels, memory records) before it reaches the database; hits are
  rejected and never echoed. Approval notes, rejection reasons, review notes
  and recovery reasons are screened, and only their length is stored.
- Database paths must resolve inside `data/` or `tests/.tmp/`; traversal,
  symlinks, junctions/reparse points, NTFS alternate data streams, reserved
  device names, and hard-linked database files or sidecars are rejected before
  the SQLite open.
- All SQL is parameterized; schema initialization and version bump are atomic.
- The audit trail is append-only through ACC (SQLite triggers); it is not
  tamper-evident against anyone who can write the database file.

## Trust boundaries

- **Operator** (trusted): runs the CLI, owns the database, grants approvals,
  confirms recovery. The operator is expected to run implementation and review
  in separate sessions and keep the ledger, approval commands, and claim tokens
  outside worker-accessible workspaces.
- **Worker / implementation agent** (untrusted): sees only its task brief and
  workspace. Its only authority is the claim token while RUNNING; it cannot
  self-approve, self-review, or mutate other tasks. ACC never launches it.
- **Reviewer** (independent): distinct from the claiming agent; outcomes are
  recorded by the operator as `approved` or `revision_required`.
- **The ledger is NOT an authorization system.** Local approval and claim
  records are intent and bookkeeping, not authenticated multi-user
  authorization. Any local process that can write the database can write rows.
  The value is an append-only decision trail for a single trusted operator.
- **Actor labels are operator-supplied attribution, not authenticated
  identities.** Approval or review events recorded through the CLI by the
  same operator environment document that operator's bookkeeping — they are
  never independent multi-party review. Independent review of release
  changes follows the
  [Independent review policy](../CONTRIBUTING.md#independent-review-policy);
  ledger review events never count as that review.

## What is deliberately out of scope

- Launching agents or orchestrating sessions automatically — automated
  delegation is not implemented; it is deferred by the owner for this alpha
  (see the [roadmap](../ROADMAP.md); the historical [P2 proposal](../P2.md)
  and [pilot report](orchestrator-pilot.md) are kept for reference).
- Multi-user authentication, network services, and remote storage.
- Automatic expiration of claims, retry loops, and background workers.

## Distribution (source-only)

The public distribution is the source tree itself, obtained through
GitHub's standard source archive; there is no packaging tool. The public
source contains exactly the files in the reviewed `public-files.txt`
allowlist. The custom release builder that produced earlier local
candidates is discontinued and excluded from the public source together
with its dedicated tests, the development release manifest, private ledger
databases and logs, git bundles, pilot artifacts, credentials, and all
other development artifacts; those remain only in the development
repository, which also preserves the three previously built local release
candidates. The same fail-closed sensitive-data scanner used by the ledger
is applied over the public source during release preparation, and per-file
SHA-256 digests of the public source are recorded in the release manifest
evidence.
