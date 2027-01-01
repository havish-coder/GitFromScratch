# TinyForge

A from-scratch learning clone of Git + GitHub + Actions + CD. The full brief, working rules and grill protocol are imported below and apply in every session.

@docs/BRIEF.md

> **Two members work on this repo.** Read `HANDOVER.md` first: who owns which files, and the rules for branches and pull requests.
>
> **Commits and pull requests carry no Claude lines:** no `Co-Authored-By: Claude`, no "Generated with Claude Code".

> **Kickoff grill is complete** (ADR-001 to 007 in `docs/DECISIONS.md`). Ignore the brief's closing "Start now" line. Resume from the current milestone in `docs/PROGRESS.md`.

> **Agent team (ADR-008, overrides brief rule 7).** The main session is the **orchestrator**: it plans, splits each milestone into tasks, and assigns them to worker agents (coder, tester, researcher, code manager, verifier, and more as needed). It then integrates their results and reports to the user. Plan mode, the user's "go", tests-first and the grills stay the same.

## The team (`.claude/agents/`)

| Agent | Model | Owns | Never touches |
|---|---|---|---|
| `explainer` | claude-opus-5-6 | explaining mechanisms and code to the user; the guidance brief for tester and coder; leads the teachers | any project file |
| `teacher` | sonnet | one part of a topic, started only by the explainer | any project file |
| `researcher` | opus | primary sources, real-Git observations in a temp folder | project files |
| `tester` | sonnet | `tests/`: failing tests first, oracle-based | `src/` |
| `coder` | sonnet | `src/`: the smallest code that passes, plus a "why" for the explain-back | `tests/` |
| `verifier` | opus | independent PASS/FAIL against the plan and the oracle, tries to break the work | any project file |
| `manager` | opus | from M5: leads one part of a milestone and its workers, answers for the part (ADR-016) | the contract, other teams' files |
| `code-manager` | haiku | `docs/`, `CLAUDE.md`, `pyproject.toml`, git hygiene, commits only on the user's ask | `src/`, `tests/` |

**Standard flow per mechanism:** researcher → (user predicts and observes) → explainer (guidance brief) → tester (red) → coder (green) → verifier (PASS) → code-manager (notes) → explainer explains to the user → orchestrator grills.
The orchestrator passes the explainer's brief to the tester and the coder, and gives the explainer the pending grill questions so it doesn't reveal the answers.
Only one writer per set of files at a time. The orchestrator owns the plan, the integration and the final report.
Finding and reading files goes to Haiku agents (`search`, `grep`, `docs`); the main session only orchestrates.

## Current milestone

**M9: the extras (member 2), and M5b: packfiles (member 1), side by side.** M9 now: issues, contract `docs/contracts/m9-issues.md`, ADR-033; then squash merge and webhooks, each in its own pull request. Secrets and artifacts only after talking to member 1. M5b: `docs/contracts/m5b.md` and ADR-020, in pull request 11. M0 to M8 are built and merged into main: M7 (`docs/contracts/m7.md`, ADR-018, ADR-019), M8 (`docs/contracts/m8.md`, ADR-006, ADR-032). The M2 to M8 grills are still owed, and the M0 and M1 grills ended early at the user's request; their revisit items are in `docs/PROGRESS.md`. See `docs/PROGRESS.md` for status and `docs/DECISIONS.md` for every design decision (ADRs).

## Stack (ADR-001)

- Python 3.13 for `tgit`, the Forge server and the runner.
- FastAPI for the server (from M5).
- PostgreSQL in Docker (from M5).
- API first, then a simple functional UI.
- Who writes the code: Claude writes the code in small pieces, and the user explains each piece back (ADR-002).
- Object format: byte-compatible with Git (ADR-003).

## Setup, run, test (PowerShell, from the project root)

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python -m ensurepip --upgrade   # this machine's venvs come without pip
.\.venv\Scripts\python -m pip install -e ".[dev,server]"
.\.venv\Scripts\python -m forge setup           # once: writes .env
docker compose up -d --wait                       # our PostgreSQL, port 5434
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\tgit --version
```

## Layout

- `src/tgit/`: the `tgit` package. The `tgit` command maps to `tgit.cli:main`.
- `tests/`: pytest. `conftest.py` has the `scratch` fixture and the `git` fixture (the isolated real-Git oracle, `run_git`; always pass `cwd=scratch`).
- `src/forge/`: the Forge server (from M5), with the workflow engine (M7) and the rules of deployment (M8).
- `src/runner/` and `src/deployer/`: the programs that run jobs (M7) and deployments (M8) in Docker.
- `docs/`: BRIEF, DECISIONS (ADRs), PROGRESS, `contracts/` (interfaces between teams), and `learning/NN-<topic>.md` notes.

## Windows rules (must follow)

- Always use `py -3.13` or `.venv`. Plain `python` on this machine is **3.10**.
- Real Git used as an oracle runs with `-c core.autocrlf=false`. Hash with `git hash-object --no-filters`.
- `tgit` reads and writes files in **binary mode**. Tree entries default to mode `100644`, because Windows has no exec bit.
- Tests create `.tgit` repos **only under pytest's `tmp_path`**, never in the project root.
- The project's own repo has `core.autocrlf false` and `.gitattributes` `* -text`, so files are stored byte-for-byte.
- Docker must be running before M5 (PostgreSQL) and M7 (runners), and for M8 (deployments).
