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
4. Describe what changed, what is implemented vs planned, and the test
   results. Outside contributors do this in a pull request; a pull request
   is not required for the independent review itself (step 5).
5. An independent review of the actual code and tests is required before
   release, as set out in the
   [Independent review policy](#independent-review-policy) below. For
   outside contributors the pull request is the normal place for that
   review. Ledger review events are operator-supplied bookkeeping and never
   count as the independent review. Reviews check the criteria below; expect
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

## Independent review policy

Independent review of the actual code and tests is mandatory for every
change included in a release. It does not have to take place in a pull
request.

- At least one reviewer is independent of the change's author: a different
  person, or an AI model from a different model family than the model that
  implemented the change.
- The review covers the full diff of the code and tests at a named commit,
  and the test suite is re-run on that commit before acceptance.
- The owner keeps a review record naming each reviewer, whether the reviewer
  is a person or an AI model, the reviewed commit, the findings and their
  resolution, and the owner's acceptance decision. The record may be a pull
  request or kept outside the repository.
- Ledger `review` events are operator bookkeeping and never count as the
  independent review.
- The owner decides acceptance.

## Task lifecycle discipline

Work on this repository is tracked in its own ledger (`python -m acc.tasks`).
For non-trivial contributions, record the task, drive it through planning,
approval, an execution claim, and submission for review. Record a review
outcome only from a genuine independent review under the
[Independent review policy](#independent-review-policy) — never for your own
change; actor labels are operator-supplied attribution, not authenticated
identities. Link engineering
decisions and blockers to the task (`decision-register --task ...`). See the
[synthetic walkthrough](examples/workflow.md).

## Reporting issues

- Security problems: follow [SECURITY.md](SECURITY.md) — private reporting
  only, never a public issue.
- Bugs and proposals: open an issue with reproduction steps, environment
  (OS, Python version), and observed vs. expected behavior.
