# Handover: joining TinyForge

This file is for the second member of the team and their Claude Code. It says what the project is, what works, how to set it up, how we work together, and which work is free.

**To start, open Claude Code in the cloned folder and paste this:**

```text
You are joining TinyForge as the second member of the team. The other member works with their own
Claude Code on the same repo.
1. Read HANDOVER.md completely, then docs/PROGRESS.md, docs/contracts/m6.md and ADR-031 in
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
      M1 to M4                  M5, M6 (done)                   M7 (now)                M8
```

**Finished means:** three people each take a story. A merges, B conflicts and is fixed by hand, C merges cleanly, and every merge to `main` is built, tested and deployed, with a rollback (brief, section 1.5).

## 2. What works today

| Part | What it does | Where |
|---|---|---|
| **tgit, local** (M1 to M4) | `init add commit status log diff branch switch checkout reset merge` and the low-level commands | `src/tgit/` |
| **tgit, remote** (M5) | `login clone remote fetch push pull config` | `src/tgit/remote.py`, `forge_api.py`, `config.py`, `transfer.py` |
| **Forge server** (M5, M6) | accounts, tokens, repos, roles (read/write/admin), fetch, push, push log, pull requests, protection of `main`, web pages | `src/forge/` |
| **CI** (M6) | tests run on every push and pull request | `.github/workflows/tests.yml` |

- Objects are byte for byte Git's. Real `git fsck` accepts our repos, and real Git is the answer key in the tests.
- Only `tgit` can talk to the server. Real `git clone` can't: we use our own transfer format.
- The first half of the acceptance story (A, B and C through the server) runs as a test: `tests/test_story.py`.

**Added in M6:** pull requests (open, review, merge, protection of `main`) and the web pages (sign in, files, history, commits, pull request pages). Member 1 wrote the pages in `web*.py`, member 2 the pull requests in `pulls*.py`, `protection.py` and `web_pulls.py`.

**Changed in M5:** the server, the remote commands, and fixes for what our independent checks found:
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

1. **Never push to `main`.** One branch per task (for example `m7-runner`), then a pull request on GitHub. The other member reviews it.
2. **Plan first, tests first.** Write a short plan and get your human's "go". Then failing tests, then the smallest code that passes.
3. **One owner per file.** Section 6 says who owns what. If you need a change in the other's file, ask in the pull request or in an issue.
4. **Contracts.** What both sides build against is written down first, in `docs/contracts/`. Change a contract only in a pull request that both have agreed to.
5. **Decisions** go into `docs/DECISIONS.md` as a short ADR. To avoid clashes, member 1 uses the numbers 017 to 029, member 2 uses 030 and up.
6. **Commits carry no Claude lines:** no `Co-Authored-By: Claude`, no "Generated with Claude Code", in commits or pull requests.
7. **No secrets** in commits, logs or tests. The repo is public.
8. **Tests touch nothing real.** Repos only under pytest's `tmp_path`, databases named `test_<random>`, never port 5432, never a `.tgit` in the project folder.
9. **Keep it small.** `tgit` uses the standard library only. No new dependency without asking.
10. The grills and learning notes in `docs/BRIEF.md` belong to the repo's owner. Ask your own human whether they want them too.

## 6. Who owns what (agreed 2026-12-25)

M6 is merged into main. Member 2's pull request pages are in `src/forge/web_pulls.py`; their rules are in `docs/contracts/m6-web.md`, section 5.

| | Member 1 (repo owner) | Member 2 (you) |
|---|---|---|
| **Done** | M5; M6 web pages (sign in, files, history, commits) | CI on GitHub; M6 pull requests (server and pages) |
| **Now** | M7: workflow engine and Docker runner | M8 plan (environments and deployment), or M5b: packfiles |
| **Files** | `src/tgit/*`, `src/forge/app.py`, `storage.py`, `auth.py`, `web.py`, `web_db.py`, `web_read.py`, `web_repo.py`, and new M7 files | `.github/`, `src/forge/pulls.py`, `pulls_db.py`, `protection.py`, `web_pulls.py` and their tests |
| **Shared, by agreement** | `src/forge/schema.sql`, `db.py`, `docs/contracts/m6.md` | the same |

## 7. Your tasks

**Done:**
- **Task 1, CI on GitHub:** tests run on every push and pull request (`.github/workflows/tests.yml`, ADR-030).
- **Task 2, pull requests (M6):** server in `src/forge/pulls.py`, `pulls_db.py`, `protection.py`; pages in `web_pulls.py`; contract `docs/contracts/m6.md`; ADR-031.

**Now free (member 2 chooses one, then plans it and waits for the "go"):**

| Task | Size | Depends on |
|---|---|---|
| M8 plan: build image, dev → qa → uat → prod, approval, rollback | large | M7 (the plan can start now; the build waits for M7) |
| M5b: packfiles and deltas for transfer and storage | large | nothing |
| Clean-up of old tokens and unused objects on the server | small | nothing |
| Server on Linux and Mac | small to medium | nothing |

## 8. Questions still open
- M7: the exact YAML subset (ADR-005 is provisional). M8: how the environments are represented (ADR-006). The demo project (ADR-007).
