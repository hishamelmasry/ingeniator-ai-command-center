# Ingeniator AI release roadmap

## Owner-approved scope for v0.1.0-alpha

The owner approved public GitHub publication under Apache-2.0, using
GitHub's standard source archives. The archive contains the 25 files in
the reviewed public-files.txt allowlist. PUBLIC-MANIFEST.txt records
SHA-256 evidence locally. The discontinued builder, its dedicated tests,
and the three earlier local release candidates remain development artifacts.

The owner independently ran the public-source suite and reported 116 of 116
tests passing in 1.899 seconds. Release changes require independent review
through a native pull request before the repository and tag go public.

## Deferred work

- Automated Codex-to-GLM delegation and the [P2 trial](P2.md). The owner
  deferred this work for the alpha. This supersedes the delegation gate
  described in the [historical pilot report](docs/orchestrator-pilot.md).
- Offline Windows and Linux CI, reproducible synthetic benchmarks,
  issue templates, and pilot onboarding follow-up.

## Completed groundwork

- Persistent task registry and engineering memory with strict state
  transitions, single-execution claims, dependency enforcement, append-only
  audit, and fail-closed secret screening (P0/P1 baseline, verified; 107
  baseline tests).
- Orchestrator pilot on a synthetic task: operator-reported outcome 13/13
  pilot tests passed after two correction rounds, zero remaining P0/P1/P2
  findings; automated delegation blocked by permission requirements and not
  implemented. The pilot ran in its own isolated environment; its rounds
  are not recorded in this repository's ledger.
- Task-linked decision records from the CLI with regression tests
  (ACC-RELEASE-01).
- Two independent-audit correction rounds on the earlier local release
  candidates (ACC-RELEASE-03, ACC-RELEASE-05): repository containment,
  task/project consistency with inheritance, audit-evidence attribution
  corrected (actor labels documented as operator-supplied; native
  pull-request review requirement documented), immutable release
  directories, and expanded regression coverage. The candidates from those
  rounds are preserved as development artifacts; the builder is
  discontinued.
- Source-only scope (ACC-RELEASE-07): reviewed public-files.txt allowlist,
  clean public-source directory, per-file SHA-256 manifest evidence, and
  the Codex-identified decision regression test corrected (rejected
  decision records verified absent at the database level).
