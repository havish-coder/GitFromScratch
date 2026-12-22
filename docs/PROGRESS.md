# Progress

Status: ⬜ not started · 🔨 in progress · ✅ done (grill passed)

| # | Milestone | Status |
|---|---|---|
| — | Kickoff grill (decisions in ADR-001 to 007) | ✅ Q1–Q4 decided · Q5 provisional · Q6, Q7 stubs · Q8 skipped |
| M0 | Setup: repo, stack, test runner, CLAUDE.md | 🔨 built, tests green; M0 review + hardening in progress; M0 grill pending |
| M1 | Object store: blob/tree/commit, hash-object, cat-file, write-tree, commit-tree | ⬜ |
| M2 | Index, add, commit, refs, HEAD, log, branch, checkout, status | ⬜ |
| M3 | Myers diff + `diff` | ⬜ |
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
- M0 learning note docs/learning/00-setup.md: write after the M0 grill.

## Revisit (shaky topics from grills)

- M7: jobs run in fresh containers. How do jobs share work (artifacts, caching)? This question went unanswered in the kickoff.
