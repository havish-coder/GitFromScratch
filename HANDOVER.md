# Handover: joining TinyForge

This file is for the second member of the team and their Claude Code. It says what the project is, what works, how to set it up, how we work together, and which work is free.

**To start, open Claude Code in the cloned folder and paste this:**

```text
You are joining TinyForge as the second member of the team. The other member works with their own
Claude Code on the same repo.
1. Read HANDOVER.md completely, then docs/PROGRESS.md, docs/contracts/m9-issues.md and
   ADR-033 in docs/DECISIONS.md. Read other ADRs only when your task touches them.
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
      M1 to M4                     M5, M6                          M7                      M8
```

All of this is built. What is left are the extras (M9) and packfiles (M5b).

**Finished means:** three people each take a story. A merges, B conflicts and is fixed by hand, C merges cleanly, and every merge to `main` is built, tested and deployed, with a rollback (brief, section 1.5).

## 2. What works today

| Part | What it does | Where |
|---|---|---|
| **tgit, local** (M1 to M4) | `init add commit status log diff branch switch checkout reset merge` and the low-level commands | `src/tgit/` |
| **tgit, remote** (M5) | `login clone remote fetch push pull config` | `src/tgit/remote.py`, `forge_api.py`, `config.py`, `transfer.py` |
| **Forge server** (M5, M6) | accounts, tokens, repos, roles (read/write/admin), fetch, push, push log, pull requests, protection of `main`, issues (M9), web pages | `src/forge/` |
| **Workflows** (M7) | YAML files in the repo start jobs in Docker, on a push, a pull request, a time or by hand; logs and checks | `src/forge/engine.py`, `workflow.py`, `jobs_db.py`, `runs.py`, `src/runner/` |
| **Deployment** (M8) | a green commit of `main` becomes one image and goes through dev, qa and uat to prod, with an approval and a way back | `src/forge/deploy*.py`, `src/deployer/` |
| **CI** (M6) | tests run on every push and pull request | `.github/workflows/tests.yml` |

- Objects are byte for byte Git's. Real `git fsck` accepts our repos, and real Git is the answer key in the tests.
- Only `tgit` can talk to the server. Real `git clone` can't: we use our own transfer format.
- The whole acceptance story runs as a test, with real containers: `tests/test_story_deploy.py`.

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

**Windows is what we test everything on.** The container tests, with the server, the engine and the deployment story, also run on Linux on GitHub. Nobody has tried a Mac.

## 5. Rules for both of us

1. **Never push to `main`.** One branch per task (for example `m7-runner`), then a pull request on GitHub. The other member reviews it.
2. **Plan first, tests first.** Write a short plan and get your human's "go". Then failing tests, then the smallest code that passes.
3. **One owner per file.** Section 6 says who owns what. If you need a change in the other's file, ask in the pull request or in an issue.
   Member 2 doesn't change these without asking first: `objects.py`, `packfile.py`, `delta.py`, `transfer.py`, `refs.py`, `remote.py` and `cli.py` in `src/tgit`, and `storage.py` and `__main__.py` in `src/forge`.
4. **Contracts.** What both sides build against is written down first, in `docs/contracts/`. Change a contract only in a pull request that both have agreed to.
5. **Decisions** go into `docs/DECISIONS.md` as a short ADR. To avoid clashes, member 1 uses the numbers 017 to 029, member 2 uses 030 and up.
6. **Commits carry no Claude lines:** no `Co-Authored-By: Claude`, no "Generated with Claude Code", in commits or pull requests.
7. **No secrets** in commits, logs or tests. The repo is public.
8. **Tests touch nothing real.** Repos only under pytest's `tmp_path`, databases named `test_<random>`, never port 5432, never a `.tgit` in the project folder.
9. **Keep it small.** `tgit` uses the standard library only. No new dependency without asking.
10. The grills and learning notes in `docs/BRIEF.md` belong to the repo's owner. Ask your own human whether they want them too.

## 6. Who owns what (updated 2026-12-31)

M0 to M8 are merged into main. Member 2's pull request pages are in `src/forge/web_pulls.py`; their rules are in `docs/contracts/m6-web.md`, section 5.

| | Member 1 (repo owner) | Member 2 (you) |
|---|---|---|
| **Done** | M5; M6 web pages (sign in, files, history, commits); M7 workflow engine and runner | CI on GitHub; M6 pull requests (server and pages); M8 deployment |
| **Now** | M5b: packfiles and deltas | M9: issues, then squash merge, then webhooks |
| **Files** | `src/tgit/*`, `src/runner/*`, `src/forge/app.py`, `storage.py`, `auth.py`, `__main__.py`, `web.py`, `web_db.py`, `web_read.py`, `web_repo.py`, and of M7: `engine.py`, `workflow.py`, `cron.py`, `jobs_db.py`, `runs.py`, `runner_api.py`, `web_runs.py` | `.github/`, `src/deployer/*`, `src/forge/pulls.py`, `pulls_db.py`, `protection.py`, `web_pulls.py`, `deploy*.py`, `web_deploys.py`, the new files of M9, and their tests |
| **Shared, by agreement** | `src/forge/schema.sql`, `db.py`, `docs/contracts/m6.md` | the same |

## 7. Your tasks

**Done:**
- **Task 1, CI on GitHub:** tests run on every push and pull request (`.github/workflows/tests.yml`, ADR-030).
- **Task 2, pull requests (M6):** server in `src/forge/pulls.py`, `pulls_db.py`, `protection.py`; pages in `web_pulls.py`; contract `docs/contracts/m6.md`; ADR-031.

- **Task 3, deployment (M8):** contract `docs/contracts/m8.md`; ADR-006 and ADR-032.

**Now: M9, the extras, in this order.** One extra is one pull request, and each starts with a short plan and contract.

| Extra | Where it stands |
|---|---|
| Issues | built, in review: contract `docs/contracts/m9-issues.md`, ADR-033, learning note 16 |
| Squash merge | after issues |
| Webhooks | after squash merge |
| Secrets, artifacts | talk to member 1 first: they change the engine and the runner |

Packfiles (M5b) are member 1's.

**Free:** clean-up of old tokens and unused objects on the server; trying the server on a Mac.

## 8. Questions still open
- How secrets reach a job, and how jobs hand files to each other (artifacts): for both members, before that part of M9.
