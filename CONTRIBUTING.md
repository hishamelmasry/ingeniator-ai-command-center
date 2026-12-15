# Contributing to Ingeniator AI Command Center

Thank you for your interest. This project is a pre-release alpha with a
strict security posture; contributions are reviewed against the boundaries
below.

## Development setup

Clone the repository, verify the baseline, and keep the full suite green for
every change:

    python -B -m unittest discover -s tests -t .

Python standard library only (minimum Python 3.12). Do not add third-party
runtime dependencies.

## How to contribute

1. Open an issue describing the problem or proposal before large changes.
2. Make the change with tests. Every new behavior needs a regression test;
   every fixed defect needs a test that fails without the fix.
3. Run the full suite (command above). All tests must pass.
4. Submit a pull request describing what changed, what is implemented vs
   planned, and the test results.
5. An independent review is required, performed through the native
   pull-request review process by a party other than the implementer.
   Ledger review events are operator-supplied bookkeeping and never count as
   the independent review. Reviews check the criteria below; expect
   correction rounds rather than silent fixes.

## Code boundaries (review criteria)

- **Never launch agents.** `acc/` must contain no subprocess, bridge, or
  provider imports; creating, approving, or claiming a task must never
  execute anything. Changes that couple the registry to any execution path
  will be rejected.
- **Fail closed.** Validation rejects unknown input; rejected content is never
  echoed, stored, or partially applied. Mutations happen inside single
  BEGIN IMMEDIATE transactions.
- **No secrets anywhere.** Never commit credentials, API tokens, private
  keys, prompts, or model responses. Test fixtures must construct synthetic
  secret-looking strings at runtime so the committed file text stays clean
  (see `SYNTHETIC_KEY` in the test suite for the pattern) — the sensitive
  scanner runs over public files at release time and rejects them otherwise.
- **Parameterized SQL only**, module-level statement constants, and no
  schema changes without a version bump and an atomic migration path.
- **Stdlib only, no new files without purpose.** New public files must be
  added to the explicit `public-files.txt` allowlist (sorted, unique,
  regular files only).
- **Documentation**: update README/architecture when behavior changes, and
  keep the implemented vs. planned distinction accurate.

## Task lifecycle discipline

Work on this repository is tracked in its own ledger (`python -m acc.tasks`).
For non-trivial contributions, record the task, drive it through planning,
approval, an execution claim, and submission for review. Record a review
outcome only from a genuine independent review performed through the native
pull-request process — never for your own change; actor labels are
operator-supplied attribution, not authenticated identities. Link engineering
decisions and blockers to the task (`decision-register --task ...`). See the
[synthetic walkthrough](examples/workflow.md).

## Reporting issues

- Security problems: follow [SECURITY.md](SECURITY.md) — private reporting
  only, never a public issue.
- Bugs and proposals: open an issue with reproduction steps, environment
  (OS, Python version), and observed vs. expected behavior.
