# Installation instructions

ACC is a pure-Python package that runs from a checkout. There is no installer,
no packaging metadata, and no third-party dependency; the standard library is
sufficient.

## Requirements

- Minimum Python 3.12 (`python --version`). Tested only with CPython 3.12;
  other Python versions are untested.
- Tagged alpha (`v0.1.0-alpha`): at release, tested only with CPython
  3.12.10 on Windows 11, where all 142 of its tests passed.
- Main branch: commit `d785624` passed Python 3.12 CI on Windows (154 tests
  passed) and Ubuntu (152 passed, 2 Windows-specific tests skipped) in
  [run 49666496892](https://github.com/hishamelmasry/ingeniator-ai-command-center/actions/runs/49666496892).
  macOS remains untested.
- A local filesystem location for the SQLite ledger that only the trusted
  operator can write.

## Steps

1. Clone or unpack the repository into a local directory and open a shell at
   the repository root. All commands below run from the root.

2. Verify the baseline before any use:

       python -B -m unittest discover -s tests -t .

   The expected result is `OK` with the full suite count reported.

3. Initialize the ledger database (created under the ignored `data/`
   directory; the path can be overridden with `--db`, restricted to `data/`
   or `tests/.tmp/`):

       python -m acc.tasks init

4. Try the [synthetic walkthrough](../examples/workflow.md) end to end with a
   disposable task ID.

5. For day-to-day use, keep the database and its sidecars (`-wal`, `-shm`)
   private. On a fresh checkout there is no `data/` directory; it is created on
   first use and is excluded from version control and from release archives.

## Notes and troubleshooting

- No `pip install` is needed or performed. Do not install dependencies into the
  environment; the project uses none.
- Obtain the source through GitHub's standard source distribution (the
  repository's source archive or a tagged release archive). There is no
  installer and no packaging tool; unpack the archive and work from its
  root.
- Claim tokens are read from a private stdin stream (`--token-stdin`). Generate
  them in a password manager; do not place them in commands, shell history,
  logs, or task briefs.
- Database paths are validated to reject traversal, symlinks, junctions,
  NTFS alternate data streams, and hard links. If `init` fails with
  `TASK_DB_PATH_REJECTED`, move the database under `data/`.
- On Windows, antivirus or indexing software can hold SQLite sidecars briefly
  after close; the test suite cleans scratch databases with retries. If a file
  lock persists, wait a moment and rerun.
