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

## ADR-006: Environments (stub from kickoff grill Q6, decided 2026-12-28 at the M8 plan)

**Context.** The brief wants dev, qa, uat and prod on one computer, and both delivery and deployment to compare.

**Decision.**
1. One app container for each environment, all from the *same* image, named by its hash. Configuration comes in as environment variables.
2. Ports 8001 to 8004 on 127.0.0.2 for the first repo, the next ten for the second, and so on. Not 127.0.0.1: a browser sends the Forge login to every port of that address (found by member 1).
3. Prod waits for the approval of an admin (continuous **delivery**). A switch for each repo makes it automatic (continuous **deployment**).

**Why.** Building again for each environment could give something else than what was tested. The hash makes "the same image" a fact, where a tag can be moved.

**Trade-off.** Real environments differ in more than their settings, such as data and load. These four don't.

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

Haiku does bookkeeping. Sonnet writes the tests and the code. Opus does research and verification, where careful reading and pinning down correct behavior matter most. File ownership is split so that two workers never write the same files.

## Note: level calibration (kickoff grill Q8)

Skipped as a separate step at the user's request. Depth is calibrated during each concept's "Predict" step (Part 2) instead, starting in M1.

## ADR-009: Default branch and oracle isolation (2026-12-21, M0 review)

**Context.** The machine's system gitconfig sets `core.autocrlf=true` and `init.defaultBranch=master`, and `~/.gitconfig` sets the identity. Because of this, the Git oracle was not reproducible: the same test could give different hashes or branch names on different machines.

**Decision.** The default branch is `main` for tgit and for the oracle. The brief uses `main` throughout (feature → main, branch protection on main). The oracle runs with system and global config ignored, `GIT_*` environment variables stripped, author and committer pinned, and the working directory always a scratch folder.

**Why.** Identical inputs must give identical hashes on any machine and in CI.

**Trade-off.** Tests never see the user's real git config, so config-dependent behaviour (such as autocrlf) must be tested explicitly.

## ADR-010: Object store choices for M1 (2026-12-22, M1 plan)

**Context.** M1 builds the bottom layer of tgit. Every file, folder and commit is stored under the hash of its own content. Four choices in the M1 plan change how the commands behave. Real Git also refuses to open a `.tgit` folder that lacks `HEAD`, `objects/` and `refs/`. (Removing `HEAD` gave "not a git repository".)

**Decision.**
1. `write-tree` reads the working folder in M1. Real Git reads the index, and tgit has no index until M2. In M2, `write-tree` switches to the index. The tree format does not change, only where the list of files comes from.
2. `init` moves from M2 to M1. It makes a minimal `.tgit/` with `HEAD`, `objects/` and `refs/heads/`.
3. Author and committer name, email and time come from the same variables Git uses: `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_AUTHOR_DATE`, and the `GIT_COMMITTER_*` ones. A missing name or email is an error. A missing date means the current time. Config files come later.
4. `tgit` rechecks the hash of an object on every read, so an altered object is caught at once. This is our own choice. Whether Git's own `cat-file` does the same is checked in piece 1.

**Left out of M1.** Short hashes. `.gitignore`. `--stdin`. Date formats other than `<seconds> <timezone>`. Repeated `-m`. Git's quoting of non-English file names in `cat-file -p`. Symlinks (these give a clear error).

**Why.**
- Choice 1 keeps the tree format fixed now, so M2 only changes the source of the file list.
- Choice 2 is needed because real Git refuses a `.tgit` folder without those files. Without `init`, no oracle check can run.
- Choice 3 gives both tools the same inputs, so the hashes can be compared.
- Choice 4 makes damage visible at the moment of reading.

**Trade-off.**
- `write-tree` reads the working folder now. Its file source changes in M2, so some M1 behaviour changes then.
- Every read rehashes the object. That costs one extra SHA-1 per read. We accept it to catch damage at once.
- Identity comes from `GIT_*` variables, so tgit has no config of its own yet. Until config files arrive, the user sets these variables by hand.

**Update (2026-12-22, after verification).** For names, emails, dates and messages, tgit gives exactly Git's hash or refuses with `fatal:`. It never silently differs. It trims names and emails the way Git does. It refuses dates that Git would rewrite, offsets beyond 14 hours, and more than one `-m`. Git's `cat-file` was observed to print a swapped object without complaint (only `fsck` notices), so choice 4 makes tgit stricter than Git.

## ADR-011: Explainer agent, the lead teacher (2026-12-22, user instruction after the M1 build)

**Context.** The user wants a mechanism explained properly before being grilled on it. The same understanding should also guide the tests and the code.

**Decision.**
- A new `explainer` agent, pinned to Opus 5.6 (`claude-opus-5-6`), has two jobs. It explains mechanisms and code to the user. It also writes the guidance brief that the tester and the coder work from.
- It can start up to four `teacher` subagents (sonnet, read-only) when a topic has independent parts. It merges their work into one explanation.
- The orchestrator passes the brief on, and still owns the plan and the grills.
- The approved plan, the ADRs and the tests win over the explainer's brief.

**Why.** One agent that understands the mechanism well keeps the tests, the code and the explanation consistent.

**Trade-offs.**
- It adds a step and more tokens to every mechanism, and more again when it starts teachers.
- An explanation just before a grill can give answers away. So the orchestrator lists the pending questions, and the explainer must not reveal them.
- The pinned model does not move to newer versions by itself.

## ADR-012: Index, refs and checkout choices for M2 (2026-12-22, M2 plan)

**Context.** M2 adds the staging area (index), refs, `commit`, `log`, `branch`, `status` and `checkout` to tgit. Several choices change how those commands behave. The M2 proof is the same commit hashes as real Git for the same inputs and timestamps.

**Decision.**
1. `status` always compares content by hashing the file. The sizes and timestamps stored in the index are never trusted: Git itself can store size 0 for a non-empty file. This is slower than Git but never wrong. In one case it reports more than Git: an edit that keeps the same size and has its old timestamp restored, which Git misses. The stat fields are still written in Git's layout.
2. Identity still comes only from the `GIT_*` variables. No config files yet.
3. For every message, name and path, tgit gives exactly Git's result or refuses with `fatal:`. It never silently differs (the M1 rule). One accepted exception: `.gitignore` and `.gitattributes` have no effect yet, so `add .` stores every file, byte for byte. Refusing them would make most real projects unusable. `log` has two small exceptions: a `.mailmap` file has no effect, and tab alignment can differ after a few rare characters.
4. `log --graph` and `branch -d` wait for M4. `--graph` needs merges, and `branch -d` needs the "already merged" check.
5. `write-tree` changes only its source: it reads the index instead of the working folder. The tree format does not change (ADR-010, choice 1).
6. Checkout safety rule: checkout works out every change first. If uncommitted work or an untracked file would be lost, it refuses before touching anything. A file that already holds the target's content is accepted, where Git refuses. That is safe, because the content is already stored, and it means an interrupted switch is finished by simply running it again. From its first change until HEAD is written, a switch leaves the marker `.tgit/SWITCHING`, which holds the target. While it exists, `add`, `commit`, `update-ref` and any other switch are refused, so a half-switched folder can't be committed to the wrong branch.

**Left out of M2.** `.gitignore`, `rm`, `reset`, `restore`, config files, index versions 3 and 4, conflict stages (M4), rename detection, `add -p`, reflog, tags, `--graph`, symlinks and exec bits. If tgit meets one of these in a repo (for example index v4 or a conflicted entry), it says so with `fatal:`.

**Why.**
- Choice 1: a stored timestamp is not proof that a file is unchanged, so the content is checked.
- Choice 2 keeps the same inputs as ADR-010, choice 3, so hashes stay comparable with real Git.
- Choice 3 keeps the oracle comparisons meaningful. A silent difference would hide bugs.
- Choice 4 keeps M2 small. The merge-related commands wait until merges exist.
- Choice 5 keeps the tree format fixed, so M2 only changes the source of the file list.
- Choice 6 stops checkout from destroying work.

**Trade-off.**
- Hashing on every `status` is slower than Git, which trusts stat data. Acceptable at our scale.
- Identity from `GIT_*` variables only means the user sets them by hand until config files arrive.
- Leaving out `reset` and `restore` means some common Git workflows are not possible in M2.

## ADR-013: Diff choices for M3 (2026-12-22, M3 plan)

*Decided while the user was away, at their request to finish M3 alone. To review at the M3 grill.*

**Context.** M3 adds a line diff (Myers' algorithm) and the `tgit diff` command. Git's own default diff sometimes takes shortcuts that give longer scripts, and its rename detection and line counts also differ from a plain line diff. The M3 proof is an edit script of the same length as `git diff --no-indent-heuristic`, with hunk boundaries allowed to differ.

**Decision.**
1. **Algorithm.** Myers' basic greedy algorithm, not the linear-space version. It keeps only the used part of its work table at each step. Before the search, common lines at the start and end are removed, and lines that appear on one side only are set aside. Ordinary files take a fraction of a second: 10,000 lines with 100 edits about 0.01 s.
2. **The shortest script, up to 4,000 edits.** The length check uses `git diff --minimal`, because Git's default sometimes gives a longer script (for example 12 lines where 10 is possible). Above 4,000 edits the search is done in parts: it stops at the best point found and starts again from there. The result is always right. It was within 0.1% of the shortest for files sorted another way, but it can be many times longer when a block of more than 4,000 lines has moved. Git's default has a similar weakness.
3. **Sliding.** Each run of changes moves as far up as it can, then as far down. This never changes the length. It makes the output match Git's on about 97 to 99% of ordinary edits, instead of about 65% without it. Git's last step was left out at first, so a few outputs differed. *Changed in M4 (ADR-014, choice 2).*
4. **No rename detection.** A rename shows as a deleted file and a new file, in `diff` and under `commit`.
5. **Line counts under `commit`.** They come from our shortest script. On some big or repetitive files, Git counts more lines.
6. **`diff` only reads.** It takes no lock, writes nothing, stores no blob, and works during an unfinished switch.
7. **Slow cases.** Without the limit in choice 2, a 20,000-row file sorted another way needed more than 100 s and 1.3 GB. With it, about 22 s and 90 MB. `commit` compares files too, so it prints its first line before it starts on the summary.
8. **Failed summary after a commit.** A commit is never reported as failed because its summary can't be shown. The commit is already done, so tgit prints the first line, then a `warning:` on stderr, and exits 0.

**Why.**
- Choice 1: the basic algorithm is simpler to read and test, and it is fast enough at our scale. The linear-space version needs a second search and a stack.
- Choice 2: the default is not a safe length check. The `--minimal` option is. Time and memory grow with the square of the number of edits, so some limit is needed.
- Choice 3: most ordinary edits then give the same output as Git, so the byte-for-byte tests stay meaningful. The length does not change.
- Choice 4: rename detection is a separate, large feature.
- Choice 6: a read-only command should never change the repo or block a writer.
- Choice 8: the commit exists once the branch has moved, so reporting a failure would be false.

**Trade-off.**
- Minimal scripts can differ from Git's default output, in which lines are kept and in some hunk boundaries. Every difference is recorded here, and `git apply` must still turn the old file into the new one.
- A large file in a completely new order is still slow, at about half a second per 1,000 edits.
- Renames show as delete plus add, and the line counts can differ from Git's on some files.

**Known small differences.** Git treats a file above 512 MiB as binary; tgit only looks for a NUL byte. If a tracked file is replaced by a folder that is itself a repository, Git also shows that repository as a new entry; `diff` and `status` show only that the file is gone.

**Left out of M3.** Colour, pager, path arguments, `git diff <one commit>`, `--stat`, word diff, `-w`, `-U<n>`, rename detection, patience and histogram diff, `.gitattributes`, combined diffs, and `apply`. An unknown option is a usage error. `diff` with one commit is `fatal:` with a hint.

## ADR-014: Merge choices for M4 (2026-12-23, M4 plan)

**Context.** M4 joins branches: merge base, fast-forward, three-way merge, conflicts, `merge --abort`, `reset`, `branch -d` and `log --graph`. The proof is that clean merges and conflicts come out as in real Git. The user approved choices 3 to 7 with the plan. The others came up while building and were reported to the user.

**Decision.**
1. **tgit merges like `git merge -X diff-algorithm=myers`.** A plain `git merge` uses another diff, called histogram. On ordinary files they agree. On files made almost only of repeated lines they can differ: in 33 of 1,500 tiny files, one merged cleanly where the other found a conflict. The tests set Git to Myers.
2. **The diff got Git's last sliding step** (changes choice 3 of ADR-013). A merge takes its decisions from two diffs, so where a change is placed can decide between clean and conflict.
3. **More than one merge base:** refused, nothing changed. Git first merges the bases with each other. `merge-base --all` shows them.
4. **Renames are not followed.** If one side renames a file and the other edits it, tgit reports a conflict where Git merges.
5. **A file on one side and a folder of the same name on the other:** refused before anything changes. Git invents a name such as `p~HEAD`.
6. **`diff` during a conflict** prints `* Unmerged path <path>`, not Git's two-column diff.
7. **`reset`** (`--soft`, `--mixed`, `--hard`) is part of M4. **`log --graph`** draws exactly what Git draws for commits with up to two parents, and refuses more.
8. **Never lose work.**
   - `merge` refuses if an edited or untracked file is in the way, unless it already holds the result. A real merge also refuses if anything is staged. A fast-forward allows unrelated staged changes, as Git does.
   - `merge --abort` puts back only what the merge touched and keeps other staged work, which Git drops. Fixes in conflicted files are dropped, even after `add`. An edit to a file that had merged cleanly makes it refuse. It also refuses if Git started the merge and other files are staged: Git follows renames, so tgit can't tell the merge's changes from yours.
   - `reset --hard` refuses if an untracked file is in the way. Git overwrites it.
   - Whatever `--abort` and `reset --hard` throw away is first stored as a blob.
   - `add` below a conflicted path (the file became a folder) refuses. Only adding the path itself resolves it.
9. **During a merge, `switch` and `checkout` are refused in every form.** With Git's `checkout`, the merge can be forgotten without a word.
10. **An interrupted `merge`, `--abort` or `reset`** leaves the marker `.tgit/SWITCHING`, as `switch` does. It names the command that finishes the job. The marker doesn't hold a `-m` text, so repeat `-m` when you finish such a merge, or it gets the default message. If the branch had already moved, the second run only says `Already up to date.`
11. **A leftover `MERGE_HEAD`.** `commit` moves the branch first and then removes the merge files. If it is stopped in between, `MERGE_HEAD` names a commit that is already a parent of HEAD. tgit then treats the merge as over, and whatever moves HEAD or its branch removes the leftover first. Otherwise a later commit would get a wrong second parent. If Git wrote an annotated tag there, tgit uses the tag's commit, as Git does. Anything that isn't a commit is `fatal:`.
12. **Smaller differences.** `Merge made.` instead of naming a strategy, and no diffstat. `ORIG_HEAD`, `AUTO_MERGE` and `MERGE_MODE` are not written. An empty `-m` is refused before anything changes, where Git leaves the merge open. A failed `branch -d` is `fatal:` with 128 (Git: `error:`, 1). `merge-base` and `merge` read the whole history, so they refuse if any old commit is damaged; Git may not notice it. If several merge bases have the same date, plain `merge-base` may name another one than Git. An untidy `-m` is cleaned in `MERGE_MSG` at once, not at the commit; the commits are equal. In one of the random comparisons Git printed an extra `CONFLICT (file/directory)` line; the index and files were equal.

13. **Two tgit commands at once.** Locks protect the history: the second command that wants to write is refused. While a merge or switch is running, though, another command can print a misleading error. `status` may trip over a file that is just being replaced, and `add` or `commit` may say that the merge "stopped halfway". Run it again when the first one is done.

**Why.**
- Choice 1: Myers is the diff we built and understand, and it can be checked exactly against Git with one option.
- Choice 3: merging the bases first is a large addition for a rare case.
- Choice 8: a tool that joins people's work must not lose any of it.

**Trade-off.**
- A few files with many repeated lines can conflict in tgit and merge in Git, or the other way round.
- Two branches that merged each other's older commits can't be merged with tgit.
- A very large file that was almost completely rewritten merges slowly: with about 12,000 changed lines it took more than 100 s. This comes from choice 2 of ADR-013.

**Left out of M4.** Rebase, cherry-pick, squash (M9), `-X ours/theirs`, merging several branches at once, `branch -D`, merging unrelated histories, `merge --continue` and `--no-commit`.

## ADR-015: Server and transfer choices for M5 (2026-12-23, M5 plan)

**Context.** M5 adds the shared copy: the Forge server, and `clone`, `fetch`, `push` and `pull` in tgit. The exact interfaces are in `docs/contracts/m5.md`. The user approved these choices with the plan.

**Decision.**
1. **Database access:** `psycopg` 3 with SQL written by hand, no ORM (closes the open item in ADR-001). The server is plain blocking code with a connection pool.
2. **PostgreSQL 18 in Docker on port 5434.** Port 5432 belongs to a PostgreSQL that was installed on this computer before. Our code ignores every `PG*` setting and refuses port 5432.
3. **Our own transfer format:** a simple stream of loose objects. Only tgit can talk to the server. Packfiles come in M5b.
4. **Two rules for every transfer.** Labels move last, so a branch never names a commit with missing history. And a branch moves only from the place the sender last saw, checked under a lock.
5. **`pull` always merges,** like `git pull --no-rebase`.
6. **Every repo needs a login.** One you may not see answers "not found".
7. **Login:** `scrypt` for passwords. The server stores only a hash of each token. tgit keeps the token in the user's folder and refuses redirects. The server listens only on `127.0.0.1`.
8. **Limits:** 100 MiB per push, 50 MiB per object, 100,000 files per checkout.
9. **The server itself refuses a push that isn't a fast-forward,** unless forced.
10. **`fetch` keeps** `origin/x` after x is deleted on the server, as Git does. `fetch --prune` removes it. That was planned for later, but without it a new branch `x/y` could never be fetched.
11. **Names:** `GIT_*` variables win over `tgit config`, as in Git.
12. **tgit stays standard library only.** The server's packages are an optional group in `pyproject.toml`.
13. **Files hold objects and branches; PostgreSQL holds people, roles and the push log.** In a push the log row is written first, then the branch moves, then the row is committed.

**Why.**
- Choice 1: the real queries and transactions stay visible. psycopg's async mode doesn't work with Windows' default event loop.
- Choice 3: the idea of have and want can be seen without the pack format around it.
- Choice 4: it makes an interruption at any point harmless, and two people pushing at once can't lose a commit.
- Choice 9: Git leaves this check to the client by default. Branch protection (M6) needs it on the server.
- Choice 13: real Git can check the server's repos, and our own tgit code works on them unchanged.

**Trade-off.**
- Real `git clone` can't be used against our server, so the comparison uses a twin with a local remote.
- Two stores can disagree: if the last database step of a push fails, the branch has moved without a log row. The branch counts, and the server logs it.
- A transfer walks the whole history to find what is missing. That is fine at our size.

**Differences from Git** (found while building, 2026-12-24).
- `pull` refuses before it fetches when HEAD is detached, there is no upstream, or a merge is open. Git fetches first.
- `push` takes the remote and the branch, or neither. A push that is `[rejected]` exits with 1, as in Git. Every `fatal:` exits with 128, as everywhere in tgit.
- Only `switch x` creates `x` from `origin/x`; `checkout x` doesn't. There are no "ahead" and "behind" lines.
- A remote has one URL, the default fetch setting and no `pushurl`. `[include]` and `author.*` in the config are refused.
- A remote's name can't hold `/` or be `heads`, `refs`, `tags`, `remotes`, or end in `HEAD`. A branch name can't start with `remotes/`.
- Our server refuses branch names over 200 characters, and upper case in user and repo names.
- A `pull` that was interrupted while merging finishes with exactly the commit it had started with.
- `tgit` hides your token or password if a server sends it back as it is, also with invisible control characters in between. It doesn't try to recognise it in disguise: that server knows it anyway.
- A checkout also has a limit on the total length of all paths, so a huge project with very deep folders (90,000 files, 20 levels) is refused.

**Left out of M5.** SSH, tags, a global config file, shallow clones, webhooks. Web pages, pull requests and branch protection are M6.

## ADR-016: Managers and workers from M5 on (2026-12-23, user instruction)

**Context.** The user wants a team of at least 30 agents in which managers lead workers, with independent tasks running at the same time to save time.

**Decision.**
- Six managers (research, server, database, client, checking, teaching) lead 26 workers. The role is in `.claude/agents/manager.md`.
- A manager splits its part, briefs its workers, checks their results and answers for them. The orchestrator owns the plan, the contract between the teams and the report to the user.
- Teams run at the same time only where neither needs the other's result. Inside a team the order stays: failing tests, code, review.
- One writer per file. The checking manager reports only to the orchestrator.
- At most about 8 agents work at once.

**Why.** Once the interfaces are fixed in a contract, the three teams don't have to wait for each other.

**Trade-off.** Clearly more usage than one team. The time saved is limited by the steps that must wait: the contract, joining the parts, and the final checks. A wrong contract costs three teams at once, so it is written and checked first.

## ADR-017: The web pages, part 1 (2026-12-25, M6 plan)

**Context.** The server has only a JSON API. M6 adds web pages: ours first (sign in, files, history, commits), then the pages for member 2's pull requests. The interfaces are in `docs/contracts/m6-web.md`. The user approved the plan and the cyberpunk design.

**Decision.**
1. **The server builds the pages** with Jinja templates (closes the open item in ADR-001). No JavaScript in part 1.
2. **The pages are an app of their own** beside the API, in the same process. `/api` stays as it is.
3. **The browser's cookie holds the same token** as `tgit login`. `/api` ignores cookies.
4. **Every form checks the `Origin` header,** not only `SameSite`.
5. **One function decides about access,** for the API and the pages.
6. **"Last changed by" is computed,** as `git log -1 -- <path>` does, for at most 1,000 commits back.
7. **Our own lanes for the branch lines** instead of the text graph of `tgit log --graph`.
8. **Fonts and styles come from our server.** The pages load nothing from outside.

**Why.**
- Choice 1: one language, and HTML that works without a build step.
- Choice 4: browsers ignore the port when they decide which cookies to send. On `127.0.0.1` every other local server counts as the same site.
- Choice 5: two copies of an access rule drift apart, and the difference is a leak.
- Choice 7: the text graph moves lanes sideways to save width. Drawn lines are easier to follow when a branch keeps its lane.

**Trade-off.**
- One more package on the server (`jinja2`).
- "Last changed" and the history read many commits for each page. That is fine at our size.
- README files are shown as plain text.

## ADR-018: The workflow engine and its queue (2026-12-28, M7 plan)

**Context.** Tests take minutes, so a push can't wait for them. ADR-005 (the YAML subset) was provisional. The user chose PostgreSQL for the queue and found eight of the eleven problems below in the first plan. The interfaces are in `docs/contracts/m7.md`.

**Decision.**
1. **The queue is a table in PostgreSQL.** Runners take rows with `FOR UPDATE SKIP LOCKED`.
2. **Push and event are saved in one transaction.** A thread of the server, the engine, reads the events and creates the jobs.
3. **A lease, not a promise:** a runner has to be heard every 60 s, and every hand-out has a new key. Old keys are refused.
4. **The YAML subset of ADR-005 is confirmed,** with `schedule` and `workflow_dispatch`. Anything unknown is an error. Jobs share nothing; each starts from the commit.
5. **One run for each workflow and commit.** Runs of a schedule or of the button are extra and write no checks.
6. **A pull request tests the head of its branch,** not a trial merge.
7. **A skipped job counts as failed.**

**The eleven problems, and what answers them**

| # | Problem | Answer |
|---|---|---|
| 1 | The log of a second try looks like a copy of the first | stored under job, try and position |
| 2 | An admin turns a failed check green by hand | names with ` / ` can't be reported by people |
| 3 | A missing image is downloaded from a stranger | `--pull never` |
| 4 | A push is saved without its event | the engine looks at the newest commit of every branch once a minute |
| 5 | After a restart every running job looks dead | 60 s of patience after a start |
| 6 | Run number 21 | is saved and waits |
| 7 | "Run again" changes what a run reports | only finished runs, and they report as before |
| 8 | How a runner learns of a cancel | the answer to its next heartbeat |
| 9 | The computer slept | a gap counts as a restart, and not as running time |
| 10 | Two "Run again" of the same run | only the newest that reports; an index allows one at a time |
| 11 | The lost push was to `main` | the look covers every branch, so `main` too |

**Why.**
- Choice 1: a job and its check are saved together or not at all. With Redis beside PostgreSQL, a crash between the two would leave them disagreeing. Jobs take minutes, so the faster queue would win nothing.
- Choice 3: nobody can tell a dead runner from a silent one. The key makes the difference harmless.
- Choice 6: checks belong to the head, as in M6. The rule `up_to_date` covers what a trial merge would.
- Choice 7: otherwise a required check could be avoided by making the job before it fail.

**Trade-off.**
- A job may run twice. Harmless for tests, not for deploys (M8).
- The engine lives in the server's process: no server, no new runs. The events wait.
- Asking every two seconds is a bit slower than being told, but needs no open connection.

## ADR-019: The runner and its limits (2026-12-28, M7 plan)

**Context.** A job runs whatever somebody has pushed, on the user's own computer, beside other projects and their databases.

**Decision.**
1. **The runner is a program of its own** that knows only the server's address and a token. It never sees the database.
2. **Each job gets a fresh container without a network,** without rights, with limits for memory, CPU, processes, time and log.
3. **Only images on the runner's own list,** and it never downloads any.
4. **The files come as a tar from the server** and go straight into the container. They never lie on the computer's disk.
5. **It uses the `docker` command,** not a library.
6. **The demo project (ADR-007) is confirmed:** cleaning a CSV and training a model in M7, serving it in M8. Its tools are in our image `tinyforge/job`.

**Why.**
- Choice 2: with Docker Desktop, a container can reach the ports of the computer itself. Looking for bad code can't work, since a harmful script looks like any other. Limiting what it can reach does.
- Choice 3: otherwise a workflow could name any image on this computer and print what is inside.
- Choice 4: file names from strangers never become paths on Windows, and the antivirus has nothing to take away.

**Trade-off.**
- No `pip install` in a job: every tool has to be in the image.
- A container shares the kernel with others. It is a strong fence, not a perfect one.

## ADR-020: Packfiles and deltas (2026-12-30, M5b plan)

**Context.** Every object was a file of its own. On this computer 1,500 small ones take 10 seconds to write, because the antivirus looks at each new file, and 23 seconds to read for the first time. In one file it is 0.03 and 0.02 seconds. ADR-004 put packs into version 1. The interfaces are in `docs/contracts/m5b.md`.

**Decision.**
1. **Git's own formats,** pack version 2 and index version 2.
2. **Packs replace our stream** of ADR-015, choice 3. Routes, wants and haves stay.
3. **A received pack with 100 objects or more is kept as it is.** A smaller one is unpacked into loose objects.
4. **`gc` is started by hand and never deletes an object,** only its second copy.
5. **No lock for `gc`.** It deletes only what it has just packed and read back, and readers look again before they say "not found". Each pack gets a random name that was never used before, not its checksum as in Git, and a `.keep` file holds it until everything old is deleted.
6. **Our own limits for what comes over the network:** 50 deltas in a chain, and no delta for objects over 4 MiB.

**Why.**
- Choice 1: real Git can check every byte, as with loose objects (ADR-003).
- Choice 3: one new file for each push would soon give hundreds of packs to search through, and thousands of new files are what makes a clone slow. Git draws the line at 100 too.
- Choice 4: the antivirus has already taken a file of this project. One pack holds everything, so nobody should get one without asking.
- Choice 5: with a name made from the content, two `gc` at once could write a pack of the same name, and one would delete the other's new pack. The same happens with a real `git gc` beside ours, which does name packs by content: there the `.keep` helps, because Git respects it. We made both happen in trials: all objects were gone. A lock would only stop our own `gc`, not Git's, and one left by a crash would have to be removed by hand.
- Choice 6: to rebuild a chain, its objects have to be in memory together. Together with the limits of M5, a small push can't fill the server's memory.

**Trade-off.**
- An unreachable object is never freed.
- An old tgit can't talk to a new server. Both members update at the same time.
- Finding deltas in plain Python is slow, so we compare each object with a few others only. In a trial our packs were as small as Git's.

## ADR-030: Tests run on GitHub for every push and pull request (2026-12-24, HANDOVER task 1)

**Context.** Two members change the code. Until now the tests ran only when somebody started them, and the result depended on that computer: an older Git (2.47) made 46 tests fail, and Windows without long paths made 3 fail.

**Decision.**
- GitHub Actions, `.github/workflows/tests.yml`: Windows Server 2025, Python 3.13, the Git that GitHub installs.
- Six machines share the test files. `.github/run_tests.py` finds the files itself, so a new file can't be forgotten.
- The database is the PostgreSQL 17 that GitHub installs on its Windows machines, on port 5434.
- One last job, `all tests`, is green only if every part passed. Skipped tests are shown as notices on the run's page.

**Why.** Only Windows is tested so far, and a Windows machine there can't run our Linux container. One final job gives branch protection one name to require, however many parts there are.

**Trade-off.**
- CI uses PostgreSQL 17, we use 18. A difference between the two would show only on our own computers.
- With an open pull request each push runs twice: the branch alone, and the branch merged with `main`.
- A red check only warns. The repo's owner must require `all tests` in the settings of `main` to block a merge.

## ADR-031: How pull requests work (2026-12-24, HANDOVER task 2; agreed by both on 2026-12-25)

**Context.** M6 adds pull requests, reviews and a protected `main` to the server. Branches are files and everything else is in PostgreSQL, so a merge has to change two stores that can't change in one step. The exact interfaces are in `docs/contracts/m6.md`.

**Decision.**
1. **The merge is saved as a plan first,** then `main` moves, then the row is finished. After a crash the server looks whether `main` holds the planned commit and corrects the row.
2. **The branches decide,** not the database, as in M5.
3. **The head isn't stored** while a pull request is open. It is read from the branch, and each review names the commit it is about.
4. **An approval ends with the next push. A request for changes doesn't.**
5. **Protection is off at first** and, once on, binds admins too.
6. **Merging is slow work outside the locks,** repeated if `main` moved meanwhile.
7. **Merge commits carry** `<name>@users.tinyforge.invalid`, because our accounts have no email.

**Why.**
- Choices 1 and 2: HANDOVER suggests RefGate's way, where the database decides and the files are repaired from it. But M5's pushes already let the files decide. Two opposite rules for the same branch would be hard to get right, and real Git can only check the files.
- Choice 3: a stored head would be a second truth, which every push would have to update.
- Choice 4: otherwise code nobody has seen could be merged, or a tiny push could remove an objection.

**Trade-off.**
- Two transactions for each merge, and every move of `main` first looks for an unfinished plan.
- Showing a pull request computes the merge again. The answer depends only on two commits, so it can be cached.

## ADR-032: The deployer (2026-12-28, M8 plan)

**Context.** A deployed app keeps running, has a port and gets requests. A job has none of that: it ends, and it has no network (ADR-019). A job may also run twice, which a deployment has to survive. The interfaces are in `docs/contracts/m8.md`.

**Decision.**
1. **A program of its own, with its own token.** The runner gets no new rights.
2. **A deployment says what should run, not what to do.** So doing it twice gives the same result, and after a crash the deployer compares Docker with the records.
3. **The new version starts beside the old one** and takes over only after a smoke test. A second test through the real port can still switch back.
4. **A closed network and a gateway of ours.** The gateway reads from a small file which container is the current one.
5. **No Dockerfile from the repo,** only a base image from the deployer's list and a start command.
6. **The same table for building and deploying:** `build` is the first stage.

**Why.**
- Choice 1: the runner executes what anybody pushed. Whoever breaks out of a job should not find the rights to change prod.
- Choice 4: in our trial, an app on a normal Docker network reached both databases of this computer. On the closed network it reached nothing. Switching through the file lost none of 2,071 requests; moving a network name left 4 of 355 without an answer.
- Choice 3: a release that waits for an approval never blocks a rollback, because going back is what has to work when something is wrong.
- Choice 5: a Dockerfile can name any image and run anything during the build.

**Trade-off.**
- For a moment two versions run side by side. An app with a database would have to be ready for that.
- Only apps that need nothing but the files of the repo and the base image can be deployed.

## ADR-033: Issues (2026-12-31, M9 plan)

**Context.** The brief wants a basic issue tracker that is linked from pull requests. The interfaces are in `docs/contracts/m9-issues.md`.

**Decision.**
1. **One row of numbers for issues and pull requests,** in two tables.
2. **`Fixes #12` is read once,** when the pull request is opened, and saved as a link.
3. **The merge closes the issues in the transaction that finishes it.**
4. **An issue can be opened again,** a pull request still can't.
5. **What was said and done is one list,** to which rows are only added.

**Why.**
- Choice 1: with two rows of numbers, `#12` could mean two things. One table for both would give every issue empty columns for branches and commits, and every query about pull requests would have to leave the issues out.
- Choice 2: the page can say what a merge will close before anybody clicks. Texts can't be edited, so the link can't become wrong.
- Choice 3: the merge already survives a crash, because `settle` finishes it. The issues get that for free.
- Choice 4: a bug can come back. A pull request hangs on commits and branches that have moved on.

**Trade-off.**
- The database can't refuse the same number in both tables. Only the lock on the repo's row prevents it.
- A pull request that names an issue which is written only later isn't linked.
- `Fixes #12` in a commit message does nothing, other than on GitHub.
