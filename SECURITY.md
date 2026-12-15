# Security policy

## Supported versions

| Version | Status |
|---------|--------|
| 0.1.0-alpha (pre-release) | supported until the first tagged release |

ACC is a pre-release alpha. Fixes apply to the current development line only;
there are no backports.

## Scope

This policy covers the public source contents only: the task registry
(`acc/tasks/`), the engineering-memory store, the sensitive-data scanner
(`acc/policy.py`), the operator CLI, and the tests. It does not cover your
ledger database contents, your choice of provider or model, or anything you
build on top of the worker contract in `acc/providers.py`.

## Trust model

ACC is designed for a single trusted local operator. Actor names in the
ledger are operator-supplied attribution labels, not authenticated
identities: **the ledger is bookkeeping and an append-only history, not an
authorization boundary, and it is not tamper-evident: anyone who can write
the SQLite file can change or remove history (including the triggers)
without detection.** Approval or review events recorded through the CLI by
the same operator environment are operator bookkeeping and never constitute
independent review. Independent review of release changes follows the
[Independent review policy](CONTRIBUTING.md#independent-review-policy);
ledger review events never count as that review. Any local process that can
write the SQLite file can write rows. Security therefore depends on the
operating environment: keep the `data/` directory (and any `--db` location)
readable and writable only by the operator account.

## Security properties (implemented and tested)

- **No agent launching.** The package contains no subprocess, bridge, or
  provider imports; creating, approving, or claiming a task never executes
  anything. This is regression-tested.
- **Append-only audit trail.** UPDATE and DELETE on the audit `events` table
  are rejected by SQLite triggers; every lifecycle change writes an event
  inside the same transaction as the change. The triggers stop accidental
  changes made through ACC; they do not stop anyone who can write the
  database file.
- **Claim tokens are digests.** Only SHA-256 digests of claim tokens are
  stored; tokens are read from a private stdin stream, must be fresh per
  claim, and are never echoed in output, events, or errors. Worker-controlled
  transitions require the active token; stale or released tokens are rejected.
- **Single active execution claim per task** enforced by a partial unique
  index; the approver cannot claim, the claiming agent cannot review, and the
  assigned agent cannot approve or reject.
- **Strict state machine** with gated transitions so approval and review
  outcomes cannot be recorded through side doors. A task awaiting approval
  leaves that state only through `approve` (to APPROVED) or `reject` (back to
  PLANNED, recorded as an `approval_rejected` event).
- **Fail-closed sensitive-data screening** on every text and identifier field
  ACC stores (task and project identifiers, titles, agent and actor labels,
  memory records). Approval notes, rejection reasons, review notes and
  recovery reasons are screened, and only their length is stored. Rejected
  content is never stored and never reflected in error messages.
- **Display-safe text.** Task titles, agent and actor labels (including the
  expected agent checked on release), claim tokens, and memory titles,
  project IDs and actors refuse control characters (newline, carriage
  return, tab and the escape that starts ANSI sequences among them), Unicode
  line and paragraph separators, and bidirectional embedding, override and
  isolate controls. Text stored through ACC therefore cannot add lines or
  terminal escape sequences to CLI output, or reorder it with those
  controls; directional marks and right-to-left text are accepted as
  ordinary text. Notes and reasons may contain line breaks and tabs but no
  other control characters. Identifiers must match their pattern as a whole,
  so a trailing newline is rejected. The CLI also prints any such character
  as an escape, which covers ledgers written by earlier versions of ACC. A
  database file changed outside ACC is not covered: text in it that is not
  valid UTF-8 ends the command with a raw Python error that can show that
  text unescaped.
- **Hardened database paths.** Traversal, symlinks, junctions/reparse points,
  NTFS alternate data streams, reserved device names, and hard-linked database
  files or sidecars are rejected before open; databases must live under
  `data/` or `tests/.tmp/`.
- **Parameterized SQL only; atomic schema initialization; WAL with default
  FULL durability.**

## Known limitations

- The sensitive-data scanner is heuristic (regex patterns). It is defense in
  depth against accidental leakage, not proof of absence. Operators must still
  avoid persisting prompts, model responses, credentials, or sensitive project
  content.
- There is no multi-user authentication and no encryption at rest; the
  database and its sidecars must be protected by filesystem permissions.
- There is no automatic claim expiry; recovery of an abandoned claim is a
  manual, operator-confirmed, audited action.

## Reporting a vulnerability

Report privately through GitHub Security Advisories ("Report a vulnerability"
on the repository Security tab). Do not open a public issue for security
problems. Include a description, reproduction steps, affected version, and
impact. Reports in English or Arabic are welcome. The maintainer acknowledges
reports and responds according to the advisory timeline; there is no bounty
program.
