# TinyForge design decisions

One short entry per decision: context → decision → why → trade-off.

## ADR-001: Stack (2026-12-21, kickoff grill Q1)

**Context.** We need a language for `tgit`, the Forge server and the runner, plus a web framework, a database and a frontend approach. Installed on the machine: Python 3.13 (`py`), Node 24, Rust 1.87, Git 2.56, Docker 28.4. Go is not installed.

**Decision.**

| Part | Choice |
|---|---|
| Language (tgit, server, runner) | Python 3.13 |
| Web framework | FastAPI |
| Database | PostgreSQL, running in Docker |
| Frontend | REST API first. A simple functional UI with only the essential components, built for testing. Visual polish comes later. |

**Why.**
- Python: `hashlib`, `zlib` and `struct` are in the standard library, so the code stays close to the mechanism. The demo data-science project is Python too.
- FastAPI: typed request and response models, and async support that suits live log streaming in M7.
- PostgreSQL: what a real forge runs, with proper concurrent writers.
- API-first frontend: the learning goals are Git, PRs and pipelines, so the UI starts minimal.

**Trade-offs.**
- Python is slower than compiled languages. Irrelevant at our scale.
- FastAPI adds async and dependency injection as extra concepts.
- PostgreSQL means Docker Desktop must be running from M5 onward, for the server and its tests. Claude recommended SQLite for this reason; the user chose PostgreSQL.
- The UI will look plain until we come back to it.

**Still open (decide in the milestone plan).**
- M5: PostgreSQL driver, and plain SQL versus an ORM.
- M6: templating approach for the simple UI (Jinja templates are the default candidate).

## ADR-002: Who writes the code (2026-12-21, kickoff grill Q2)

**Context.** The project is for learning. The core algorithms (hashing and object storage, Myers diff, merge base, three-way merge) can be written by the user, by Claude, or a mix.

**Decision.** Claude implements everything, in small pieces. After each piece the user explains how it works in their own words, and the grill checks that explanation.

**Why.** It keeps the pace up across ten milestones while still forcing the user to understand each mechanism.

**Trade-off.** Reading code teaches less than writing it. To compensate: pieces stay small, every piece gets a "why" explanation before the code (Part 0, rule 4), and the user's explain-back must be good enough to pass the grill before we move on. The user can switch to writing a specific algorithm themselves at any milestone.

**Update:** superseded in part by ADR-008 — the code is now written by worker agents (tester, coder) under the orchestrator; the user's explain-back is unchanged.

## ADR-003: Byte-compatible with Git (2026-12-21, kickoff grill Q3)

**Context.** tgit can store objects in Git's exact format or in one we design ourselves.

**Decision.** Fully byte-compatible with Git:
- Loose objects use `"<type> <size>\0<content>"`, are hashed with SHA-1, compressed with zlib, and stored at `.tgit/objects/ab/cdef…`.
- Trees follow Git's entry format and sort order.
- The index uses Git's binary index format (version 2).

**Why.** Real Git becomes a free correctness oracle. `git --git-dir=.tgit cat-file -p`, `git fsck`, `git ls-files --stage` and matching hashes all check our code against the real thing.

**Trade-off.** We must follow Git's awkward rules exactly: tree entries are sorted as if directory names end in `/`, the index is binary with padding, and on Windows we must avoid line-ending conversion (`core.autocrlf false`, `hash-object --no-filters`, binary file I/O, mode `100644` by default).

## ADR-004: Scope cuts for v1 (2026-12-21, kickoff grill Q4)

**Context.** Git, GitHub and Actions are huge. We cut what the acceptance scenario (brief §1.5) does not need.

**Decision.**
- **Out of v1:**
  - Rebase, cherry-pick and stash.
  - Submodules, symlinks and exec bits. Trees hold only regular files (`100644`) and directories (`40000`).
  - Real security: simple password/token auth with no hardening.
  - Multi-machine setups: all runners and environments run on this one machine.
- **In v1, by the user's choice:** packfiles and delta compression. This moves them out of the M9 stretch list. Remotes start in M5 with a loose-object protocol; packfiles come after it works.

**Why.** Each cut item rewrites history, deals with platform-specific file types, or is production hardening. None of them teaches the core mechanisms. Packfiles stay because they show how Git really stores and transfers data, and they correct the misconception that Git's object model stores diffs.

**Trade-off.** v1 can't replay commits (no rebase), and it has no protection against a hostile user. Packfiles add real work: the pack format, the `.idx` index, and copy/insert deltas.

**Placement.** Packfiles get their own milestone, **M5b**, after the loose-object protocol works. Approved with the M0 plan.

## ADR-005: Workflow YAML subset — provisional (2026-12-21, kickoff grill Q5)

**Context.** The brief says to design the YAML grammar together and start from a minimal subset.

**Decision (provisional, confirm at M7 planning).**

```yaml
name: ci
on:
  push:
    branches: [main]      # optional branch filter
  pull_request: {}        # opened or synchronized
jobs:
  test:
    image: python:3.13-slim
    steps:
      - run: pip install -e . && pytest
  lint:
    image: python:3.13-slim
    needs: [test]
    steps:
      - run: ruff check .
```

- In: `name`, `on.push` (with optional `branches`), `on.pull_request`, `jobs.<id>.image`, `jobs.<id>.needs`, `steps[].run`.
- Added during M7, because the acceptance scenario (§1.5) needs them: `on.schedule` (cron) and `on.workflow_dispatch`.
- Out for now: `env`, secrets, matrices, `if:` conditions, reusable `uses:` actions.

**Why.** It's the smallest grammar that produces a red or green status check on a PR.

**Trade-off.** No sharing between jobs yet: each job runs in a fresh container. Open grill question for M7: how would jobs share work (artifacts, caching)?

## ADR-006: Environments — stub, decide at M8 planning (kickoff grill Q6)

**Default candidate.** One container per environment (`dev`, `qa`, `uat`, `prod`), all running the *same* image tag (the commit hash), on separate ports (8001–8004), with per-environment config passed as environment variables. Prod uses continuous **delivery** (a manual approval gate) by default, with a switch for continuous **deployment** so we can compare the two.

## ADR-007: Demo project — stub, decide at M7 planning (kickoff grill Q7)

**Default candidate.** A small Python package that cleans a CSV (drops bad rows, normalizes columns), trains a simple scikit-learn model, and serves `/predict` over HTTP. Its tests check the cleaning rules, a minimum model accuracy, and the API response shape.

## ADR-008: Work is split across an agent team (2026-12-21, user instruction during M0)

**Context.** The brief (Part 0, rule 7) kept planning, edits and final checks in the main session, and used subagents only for lookups. The user wants the project run like a company instead.

**Decision.** From now on:
- An **orchestrator** (the main session) splits each milestone into tasks and hands them out.
- **Worker agents** do the tasks:
  - **coder:** writes the implementation.
  - **tester:** writes the failing tests first, including the Git-oracle tests.
  - **researcher:** reads docs and reference source (Pro Git, gitformat docs, Gitea, nektos/act).
  - **code manager:** looks after the repo: git hygiene, project structure, keeping the notes up to date.
  - **verifier:** independently checks the work against the tests, the oracle and the plan.
  - More roles get added as they're needed.

This replaces brief rule 7 for this project.

**Unchanged.** Plan mode and the user's "go" before each milestone. One milestone at a time. Tests first. Explaining the why before code. The grills. The user's explain-back (ADR-002).

**Trade-offs.**
- Each agent starts cold, so it costs more tokens and needs a self-contained brief.
- Two writers must never edit the same files at once.
- The orchestrator still owns the plan, merges the results, and gives the final answer to the user.

**Defined (2026-12-21).** The roles, models and file ownership live in the team table in CLAUDE.md (single source of truth): researcher and verifier on opus, coder and tester on sonnet, code-manager on haiku (changed 2026-12-22 at the user's request).

Haiku does bookkeeping. Sonnet does the code and the checking. Opus does research and tests, where careful reading and pinning down correct behavior matter most. File ownership is split so that two workers never write the same files.

## Note: level calibration (kickoff grill Q8)

Skipped as a separate step at the user's request. Depth is calibrated during each concept's "Predict" step (Part 2) instead, starting in M1.

## ADR-009: Default branch and oracle isolation (2026-12-21, M0 review)

**Context.** The machine's system gitconfig sets `core.autocrlf=true` and `init.defaultBranch=master`, and `~/.gitconfig` sets the identity. Because of this, the Git oracle was not reproducible: the same test could give different hashes or branch names on different machines.

**Decision.** The default branch is `main` for tgit and for the oracle. The brief uses `main` throughout (feature → main, branch protection on main). The oracle runs with system and global config ignored, `GIT_*` environment variables stripped, author and committer pinned, and the working directory always a scratch folder.

**Why.** Identical inputs must give identical hashes on any machine and in CI.

**Trade-off.** Tests never see the user's real git config, so config-dependent behaviour (such as autocrlf) must be tested explicitly.
