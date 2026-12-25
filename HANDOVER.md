# Handover: joining TinyForge

This file is for the second member of the team and their Claude Code. It says what the project is, what works, how to set it up, how we work together, and which work is free.

**To start, open Claude Code in the cloned folder and paste this:**

```text
You are joining TinyForge as the second member of the team. The other member works with their own
Claude Code on the same repo.
1. Read HANDOVER.md completely, then docs/PROGRESS.md, docs/contracts/m5.md and ADR-015 in
   docs/DECISIONS.md. Read other ADRs only when your task touches them.
2. Do the setup in HANDOVER.md section 4 and run the quick tests. Tell me what failed.
3. Tell me in ten lines or fewer what works today and what our task is (section 7).
4. Make a plan for the task and wait for my "go". Work on a branch, never on main.
Follow the rules in HANDOVER.md section 5. Where CLAUDE.md speaks of "this computer", it means the
other member's computer.
```

## 1. What we are building

A small, self-hosted version of Git + GitHub + GitHub Actions + deployment, written from scratch to learn how it works underneath. The full brief is `docs/BRIEF.md`.

```
 tgit (our own Git)  ──push──►  Forge server  ──events──►  Workflow engine  ──►  dev → qa → uat → prod
      M1 to M4                  M5, then M6 (PRs)               M7                      M8
```

**Finished means:** three people each take a story. A merges, B conflicts and is fixed by hand, C merges cleanly, and every merge to `main` is built, tested and deployed, with a rollback (brief, section 1.5).

## 2. What works today

| Part | What it does | Where |
|---|---|---|
| **tgit, local** (M1 to M4) | `init add commit status log diff branch switch checkout reset merge` and the low-level commands | `src/tgit/` |
| **tgit, remote** (M5) | `login clone remote fetch push pull config` | `src/tgit/remote.py`, `forge_api.py`, `config.py`, `transfer.py` |
| **Forge server** (M5) | accounts, tokens, repos, roles (read/write/admin), fetch, push, push log. JSON API only, no web pages | `src/forge/` |

- Objects are byte for byte Git's. Real `git fsck` accepts our repos, and real Git is the answer key in the tests.
- Only `tgit` can talk to the server. Real `git clone` can't: we use our own transfer format.
- The first half of the acceptance story (A, B and C through the server) runs as a test: `tests/test_story.py`.

**Changed last, in M5:** the server, the remote commands, and fixes for what our independent checks found:
- a push that moved a branch could be reported as failed when another program held a lock file open;
- two new branches such as `X/one` and `x/two`, pushed together, could end up under a wrong name on Windows;
- the branch list could fail while `a` was replaced by `a/b`;
- a branch named `head` made a repo impossible to clone (the server refuses that name now);
- two `clone` commands into the same folder could delete each other's work.

Open faults and limits: `docs/PROGRESS.md`, "Known gaps of M5".

## 3. How the code hangs together

```
src/tgit/objects.py    blobs, trees, commits: hash, read, write
src/tgit/repo.py       .tgit folder, lock files, safe replacing of files
src/tgit/refs.py       branches, HEAD, origin/...; hold_branch = lock, compare, move
src/tgit/index.py      staging area              worktree.py   files on disk, checkout
src/tgit/history.py    walking commits, merge base
src/tgit/merge.py      three-way merge of lines  operations.py merge, reset, abort
src/tgit/transfer.py   what is missing, the stream, checking what arrives (both sides use it)
src/forge/app.py       HTTP: who may do what, which fault gets which code
src/forge/storage.py   repos on disk             db.py, schema.sql, auth.py   PostgreSQL, login
```

**Two rules everything rests on**
1. **Labels move last.** A branch only ever names a commit whose whole history is stored.
2. **A branch moves only from the expected place.** "From C1 to C2" is checked under a lock. If it moved meanwhile, the push is refused.

**Where data lives:** objects and branches are files (`~/tinyforge-data/repos/<id>`). Users, tokens, repos, roles and the push log are in PostgreSQL.

## 4. Setup

You need Python 3.13, Git and Docker Desktop. The commands are for Windows PowerShell, from the project folder.

```powershell
git clone https://github.com/havish-coder/GitFromScratch
```
```powershell
cd GitFromScratch
```
```powershell
py -3.13 -m venv .venv
```
```powershell
.\.venv\Scripts\python -m pip install -e ".[dev,server]"
```
```powershell
.\.venv\Scripts\python -m forge setup
```
```powershell
docker compose up -d --wait
```

- If `pip` is missing: `.\.venv\Scripts\python -m ensurepip --upgrade`.
- `forge setup` writes `.env` with a random database password. It is ignored by Git. Never commit or print it.
- Our PostgreSQL listens on `127.0.0.1:5434`, so it doesn't clash with one on 5432.

**Quick test** (about a minute):

```powershell
.\.venv\Scripts\python -m pytest -q tests/test_auth.py tests/test_objects.py tests/test_config.py
```

**Everything:** `python -m pytest -q`. That takes long on Windows, so run files side by side and only the ones your change touches, then everything once before a PR. If an antivirus removes `tgit.exe`, 4 tests fail; `python -m tgit` does the same job.

**Run the server:**

```powershell
.\.venv\Scripts\python -m forge --port 8010
```

**Only Windows is tested.** The server's start-up uses `msvcrt`, which exists only on Windows. On Mac or Linux tell us first: making it portable is then your first task.

## 5. Rules for both of us

1. **Never push to `main`.** One branch per task (`m6-pulls`, `ci`), then a pull request on GitHub. The other member reviews it.
2. **Plan first, tests first.** Write a short plan and get your human's "go". Then failing tests, then the smallest code that passes.
3. **One owner per file.** Section 6 says who owns what. If you need a change in the other's file, ask in the pull request or in an issue.
4. **Contracts.** What both sides build against is written down first, in `docs/contracts/`. Change a contract only in a pull request that both have agreed to.
5. **Decisions** go into `docs/DECISIONS.md` as a short ADR. To avoid clashes, member 1 uses the numbers 017 to 029, member 2 uses 030 and up.
6. **Commits carry no Claude lines:** no `Co-Authored-By: Claude`, no "Generated with Claude Code", in commits or pull requests.
7. **No secrets** in commits, logs or tests. The repo is public.
8. **Tests touch nothing real.** Repos only under pytest's `tmp_path`, databases named `test_<random>`, never port 5432, never a `.tgit` in the project folder.
9. **Keep it small.** `tgit` uses the standard library only. No new dependency without asking.
10. The grills and learning notes in `docs/BRIEF.md` belong to the repo's owner. Ask your own human whether they want them too.

## 6. Who owns what (proposal, not agreed yet)

**Since 2026-12-25:** member 2 also finishes the branch `m6-pages` (`src/forge/web*.py`, `templates/`, `static/`, `tests/test_web_*.py`). The list is in `docs/NEXT.md`.

| | Member 1 (repo owner) | Member 2 (you) |
|---|---|---|
| **First** | finish and close M5 | **CI on GitHub** for this repo |
| **Then (M6)** | web pages: browse files, commits, diffs; the design | **pull requests: the server side** |
| **After that** | M7: workflow engine and Docker runner | M8: deployment, or M5b: packfiles |
| **Files** | `src/tgit/*`, `src/forge/app.py`, `storage.py`, `auth.py`, new `web*.py` | `.github/`, new `src/forge/pulls.py`, `protection.py` and their tests |
| **Shared, by agreement** | `src/forge/schema.sql`, `db.py`, `docs/contracts/m6.md` | the same |

## 7. Your tasks in detail

### Task 1: CI on GitHub (small; it also proves your setup)
Run our tests on every push and pull request with GitHub Actions.
- Windows runner, Python 3.13, Git. The database tests need PostgreSQL on port 5434 and the `FORGE_DB_*` settings. Windows runners can't run our Linux container, so find out what they offer instead.
- Split the tests into parallel jobs. Tests are never skipped silently.
- **Done when** a pull request shows a green check, and a deliberately broken test makes it red.

### Task 2: pull requests, server side (M6)
JSON API first; the pages come from member 1.
- **Pull request:** open one from a branch to `main`; list, show, close it. It shows its commits, its diff and whether it can be merged: clean, conflicts, or behind.
- **Review:** comments on lines and in general, approve, request changes.
- **Protection of `main`:** no direct push, N approvals, required checks green, optionally up to date with `main`.
- **Merge:** a merge commit with two parents, made with our own merge code. The server has no working folder, so you need a merge that works on objects only.

**What must hold**
- An approval belongs to one commit. A new push makes it stale. Nobody approves their own pull request.
- Slow work (building the merge) happens outside the lock. Under the lock, check again that both branches are where you saw them and that every rule still holds, then move `main`.
- The same request merged twice at once gives one merge commit. Many different ones at once lose nothing.
- After a crash between moving the branch and saving the row, the server puts things right by itself. Today it only logs that. RefGate's plan (the database decides, files are repaired from it) is a good model; propose how it fits here.

**First step:** write `docs/contracts/m6.md` with member 1 (tables, routes, answers), then plan.

**Done when** the brief's proof works: a merge is blocked by conflicts and by a missing approval, and stories A, B and C go through as pull requests.

### Free after that
| Task | Size | Depends on |
|---|---|---|
| M5b: packfiles and deltas for transfer and storage | large | nothing |
| Clean-up of old tokens and unused objects on the server | small | nothing |
| Server on Linux and Mac | small to medium | Task 1 helps |
| M8: build image, dev → qa → uat → prod, approval, rollback | large | M7 |

## 8. Questions still open
- Do we agree on the split in section 6?
- M7: the exact YAML subset (ADR-005 is provisional). M8: how the environments are represented (ADR-006). The demo project (ADR-007).
