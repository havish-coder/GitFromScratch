# Progress

Status: ⬜ not started · 🔨 in progress · ✅ done (grill passed)

| # | Milestone | Status |
|---|---|---|
| — | Kickoff grill (decisions in ADR-001 to 007) | ✅ Q1–Q4 decided · Q5 provisional · Q6, Q7 stubs · Q8 skipped |
| M0 | Setup: repo, stack, test runner, CLAUDE.md | 🔨 built, verified and committed; grill ended early at the user's request, scorecard in Revisit |
| M1 | Object store: init, blob/tree/commit, hash-object, cat-file, write-tree, commit-tree | 🔨 built and verified against real Git (171 tests pass, 1 skipped); grill only partly done, scorecard in Revisit |
| M2 | Index, add, commit, refs, HEAD, log, branch, checkout, status | 🔨 built and verified against real Git (482 tests pass, 1 skipped, 4 need the missing `tgit.exe`); explain-back and M2 grill pending |
| M3 | Myers diff + `diff` | 🔨 built and verified against real Git (634 tests pass, 1 skipped, 4 need the missing `tgit.exe`); explain-back and M3 grill pending |
| M4 | Merge base, fast-forward, three-way merge, conflicts | 🔨 built and verified against real Git (1,482 tests pass, 1 skipped, 4 need the missing `tgit.exe`); M4 grill pending |
| — | **Before M5:** check that the Docker daemon is running (PostgreSQL needs it) | ✅ |
| M5 | Forge server (FastAPI + PostgreSQL) + clone/fetch/push, loose-object protocol | 🔨 built and checked against real Git and a real PostgreSQL; M5 grill pending |
| M5b | Packfiles and delta compression (moved into v1 by ADR-004) | 🔨 member 1; part 1 is in pull request 11 |
| M6 | Web pages (member 1: sign in, files, history, commits) and pull requests (member 2: server, merge, protection, pages) | 🔨 built and merged into main (pull requests #1 to #5, plus CI on GitHub); M6 grill pending |
| M7 | Workflow engine: YAML subset (ADR-005), triggers, queue, Docker runner, logs, status checks | 🔨 built and merged into main (contract `docs/contracts/m7.md`, ADR-018, ADR-019, note 14) and played in the browser with real Docker; M7 grill pending |
| M8 | CD: image build, environments (ADR-006), promotion, approval gate, rollback, smoke tests | 🔨 built and merged into main (contract `docs/contracts/m8.md`, ADR-006, ADR-032, note 15), and the brief's story runs with real containers and the real scikit-learn and ruff; M8 grill pending |
| M9 | Extras (member 2): issues, squash merge, webhooks; then secrets and artifacts, after talking to member 1 | 🔨 issues: built (contract `docs/contracts/m9-issues.md`, ADR-033, note 16), in review; the others not started; M9 grill pending |

## Decisions to confirm later

- ADR-005: confirm the YAML subset at M7 planning.
- ADR-007 (demo project): decide at M7 planning.

## M5: where it stands (2026-12-24)

Contract: `docs/contracts/m5.md`. Notes: `docs/learning/10` to `12`. For the second member: `HANDOVER.md`.

- **On a real PostgreSQL 18:** the database and API tests pass, and so does the P1/P2/P3 story (`tests/test_story.py`): A is accepted, B is refused, conflicts and is fixed, C merges cleanly.
- **Four independent checks** (2026-12-24, on a frozen copy). They found five faults, all fixed, each with a test:
  - a push whose branch had moved was reported as failed when another program held `HEAD.lock` open, and the repo stayed blocked;
  - new branches `X/one` and `x/two` pushed together: both accepted, one under a wrong name;
  - listing the branches failed while `a` was replaced by `a/b`;
  - a branch named `head` made a repo impossible to clone;
  - two clones into the same folder could delete each other's work.
- **Found clean by the checks:** about 230 random sequences against real Git, the only differences in results being ones where Git's side of the test had failed; several hundred kills, full-disk and cut-connection points in `clone`, `fetch`, `push` and `pull`; 1,436 requests with every role; hostile names, objects and servers; thousands of simultaneous pushes, no accepted commit lost.
- **Not finished in the checks:** kill points in `clone`, `fetch --prune`, `login` and `remote add` were only partly run. After the fixes, the reproductions of the first three faults were repeated, but the full checks were not.
- **Still owed for M5:** the two predictions (what `fetch` changes; the second of two pushes) and the M5 grill.
- **Port 8000** may be used by another project, so start the server with `--port 8010`.

**Known gaps of M5**
- `receive` stores commits that parse but that `git fsck` complains about (no name, odd dates).
- About 500 connections open at once stop the server until it is restarted (Windows' `select`).
- Expired tokens are never deleted from the table. A killed test run leaves its `test_*` database.
- Many log-ins or pushes at once can get 503 (10 database connections; at most 4 password hashes at a time).
- The insert into `pushes` waits as long as another session locks that table. Our server never locks it.
- 200,000 tiny objects with an unknown target cost the server about 100 seconds. It needs a write role.
- Fetching 1,000 new branches takes minutes on Windows (one file change each).
- `remote add` accepts and stores a URL with a token typed into it. The URL doesn't work afterwards.
- If the server is killed between moving a branch and saving the log row, the branch counts and the row is missing.
- After a hard kill, leftover `*.lock` files must be deleted by hand, as in Git. A killed clone leaves its folder.
- `branch -r`, `switch` and `status` print some invisible characters in branch names as they are.
- The token travels unencrypted, except to an `https://` address.
- Big first transfers are slow on this computer (5,000 commits: about 5 minutes), probably because the antivirus checks each new file.

## Notes for upcoming plans

- Oracle isolation done in M0 (run_git strips GIT_* env, ignores system/global config, pins author/committer identity and dates, default branch main). Per-test dates/timezones go through run_git(env=...).
- Still owed: `docs/learning/00-setup.md`, and the "Open questions" sections in notes 01 to 03.
- M1 was built straight through at the user's request, so the predictions for blobs, trees and commits were skipped. The M1 grill ended early, so cover the rest in a later grill.
- M2 predictions were skipped, as the user asked to build straight away.
- M5: a cloned repo can hold a tiny tree that expands to billions of paths. Set a limit before `clone` checks out anything. Also, `st_birthtime_ns` (used by `add`) is missing on Linux, which matters for the M7 runners.
- **Environment, 2026-12-22 14:24:** 4 tests fail since then because `.venv\Scripts\tgit.exe` disappeared. Confirmed on 2026-12-23: Quick Heal's report of 2026-12-22 14:24:51 lists it as quarantined. The antivirus flags some PowerShell sessions and takes files they touched, small test files included. `python -m tgit` works. Restoring the file, or excluding the project folder, is the user's decision. Agents use Bash, not PowerShell.
  - Failing tests: `test_installed_tgit_ends_lines_with_lf_only`, `test_installed_tgit_prints_blob_bytes_unchanged`, `test_tgit_version_runs`, `test_tgit_without_arguments_prints_usage_and_exits_1`.

- Known small leftovers of M4, none of which loses work:
  - Ctrl-C in the instant after `commit` moves the branch still says only "interrupted".
  - A stop at a bad moment can leave `.tgit/tmp_*` files (look inside before deleting one: it can be a version of your file that tgit set aside) or a `.lock` file (the error message says what to do).
  - `switch -c` stopped after making the branch says "already exists" when repeated; use plain `switch`.
- M5: `fetch` must not move branches while `.tgit/SWITCHING` exists. `update-ref` already refuses.
- M2 notes are 04 to 06, M3's is 07, M4's are 08 and 09. Their "Open questions" are filled in after the grills.
- M3 was planned and built while the user was away, at their request, so predictions were skipped. The M2, M3 and M4 grills are owed.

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
