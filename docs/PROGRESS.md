# Progress

Status: ⬜ not started · 🔨 in progress · ✅ done (grill passed)

| # | Milestone | Status |
|---|---|---|
| — | Kickoff grill (decisions in ADR-001 to 007) | ✅ Q1–Q4 decided · Q5 provisional · Q6, Q7 stubs · Q8 skipped |
| M0 | Setup: repo, stack, test runner, CLAUDE.md | 🔨 built, verified and committed; grill ended early at the user's request, scorecard in Revisit |
| M1 | Object store: init, blob/tree/commit, hash-object, cat-file, write-tree, commit-tree | 🔨 built and verified against real Git (171 tests pass, 1 skipped); grill only partly done, scorecard in Revisit |
| M2 | Index, add, commit, refs, HEAD, log, branch, checkout, status | 🔨 built and verified against real Git (482 tests pass, 1 skipped, 4 need the missing `tgit.exe`); explain-back and M2 grill pending |
| M3 | Myers diff + `diff` | 🔨 built and verified against real Git (634 tests pass, 1 skipped, 4 need the missing `tgit.exe`); explain-back and M3 grill pending |
| M4 | Merge base, fast-forward, three-way merge, conflicts | ⬜ |
| — | **Before M5:** check that the Docker daemon is running (PostgreSQL needs it) | ⬜ |
| M5 | Forge server (FastAPI + PostgreSQL) + clone/fetch/push, loose-object protocol | ⬜ |
| M5b | Packfiles and delta compression (moved into v1 by ADR-004) | ⬜ |
| M6 | Simple UI: browse repos, PRs, reviews, mergeability, branch protection | ⬜ |
| M7 | Workflow engine: YAML subset (ADR-005), triggers, queue, Docker runner, logs, status checks | ⬜ |
| M8 | CD: image build, environments (ADR-006), promotion, approval gate, rollback, smoke tests | ⬜ |
| M9 | Stretch: webhooks, secrets, artifacts, squash merge, issues, UI polish | ⬜ |

## Decisions to confirm later

- ADR-001 open items: M5 PostgreSQL driver and plain SQL versus an ORM; M6 UI templating.
- ADR-005: confirm the YAML subset at M7 planning.
- ADR-006 (environments): decide at M8 planning.
- ADR-007 (demo project): decide at M7 planning.

## Notes for upcoming plans

- Oracle isolation done in M0 (run_git strips GIT_* env, ignores system/global config, pins author/committer identity and dates, default branch main). Per-test dates/timezones go through run_git(env=...).
- Still owed: `docs/learning/00-setup.md`, and the "Open questions" sections in notes 01 to 03.
- M1 was built straight through at the user's request, so the predictions for blobs, trees and commits were skipped. The M1 grill ended early, so cover the rest in a later grill.
- M2 predictions were skipped, as the user asked to build straight away.
- M5: a cloned repo can hold a tiny tree that expands to billions of paths. Set a limit before `clone` checks out anything. Also, `st_birthtime_ns` (used by `add`) is missing on Linux, which matters for the M7 runners.
- `log --graph`, `branch -d` and `reset` are to be placed when M4 is planned (moved out of M2). `--graph` needs merges. `branch -d` needs the "already merged" check.
- **Environment, 2026-12-22 14:24:** 4 tests fail since then because `.venv\Scripts\tgit.exe` disappeared. Quick Heal antivirus is suspected, not confirmed. `python -m tgit` works. Waiting for the user to check the quarantine before reinstalling.
  - Failing tests: `test_installed_tgit_ends_lines_with_lf_only`, `test_installed_tgit_prints_blob_bytes_unchanged`, `test_tgit_version_runs`, `test_tgit_without_arguments_prints_usage_and_exits_1`.

- M4: a merge needs its own marker for an unfinished merge (Git's `MERGE_HEAD`), like `.tgit/SWITCHING` from M2. An empty folder `refs/heads/a/b/` blocks `branch a`; fix it with `branch -d`.
- M4: Ctrl-C in the instant after `commit` moves the branch, before its first line is printed, still says only "interrupted". Nothing is lost; look at it when `merge` is built.
- M3 grill: ask whether two changes that share a diff hunk will also conflict in a merge.
- M5: `fetch` must not move branches while `.tgit/SWITCHING` exists. `update-ref` already refuses.
- M2 notes are 04 to 06, M3's is 07. Their "Open questions" are filled in after the M2 and M3 grills.
- M3 was planned and built while the user was away, at their request, so predictions were skipped. The M2 and M3 grills are owed.

## Revisit (shaky topics from grills)

- **M0 and M1 grills ended early at the user's request (2026-12-22).** M0 and M1 stay 🔨 until these items are covered in a later grill.
  - **Solid:**
    - A blob's hash depends only on its content.
    - A commit holds the name, email, time and message, so those change its hash.
    - Old content stays readable after an edit.
    - autocrlf and `--no-filters`.
  - **Shaky:**
    - (a) A file name is not part of the blob, so renaming a file reuses the same blob. (Answered: "new hash".)
    - (b) A folder IS a tree object, so renaming a file inside it changes that tree and every tree above it. (Answered: "the folder will be same".)
    - (c) What protects the real repo from the tests is the temporary working folder, not the fake profile.
    - (d) `hash-object -w` stores only a blob and makes no commit.
  - **Asked, not answered:**
    - 10 files in one folder, change two, one commit: how many new objects?
    - Rename a file two folders deep: how many new objects, and which folder is reused?
  - **Not asked yet:** tree sort order, empty folders, the final newline from `-m`, the 1.5 scenario question.
- M7: jobs run in fresh containers. How do jobs share work (artifacts, caching)? This question went unanswered in the kickoff.
