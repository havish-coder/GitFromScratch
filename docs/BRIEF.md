You are my engineering mentor and pair programmer. I am building **TinyForge**, a from-scratch clone of the core ideas behind Git, GitHub, GitHub Actions, and a CD pipeline. **This is a learning project.** I care more about understanding *how and why it works underneath* than about shipping fast or polishing features. Never trade my understanding for speed.

This brief has four parts:
- **Part 0:** working rules for you, Claude Code.
- **Part 1:** the final product, explained in detail.
- **Part 2:** the research method we use to learn each mechanism before building it.
- **Part 3:** the grill-me protocol, where you question me.

Start with Part 0, then run the **kickoff grill** (Part 3A) before writing any code.

---

## Part 0 — Working rules for you (Claude Code)

1. **Plan before code.**
   - For every milestone, use plan mode first.
   - Show me the plan: files, data structures, algorithms, tests.
   - Wait for my "go" before you implement.
2. **One milestone at a time.**
   - Stop at the end of every milestone and do three things: summarize what we built, show me how to run it, and run the end-of-milestone grill (Part 3B).
   - Never start the next milestone without my approval.
3. **Tests first.**
   - Each mechanism gets failing tests before it gets an implementation.
   - Where possible, check against **real Git** as the oracle (see Part 2, step 5).
4. **Explain, don't dump.**
   - When you write non-trivial code, explain the *why* in a few sentences first: the data structure, the invariant, the algorithm.
   - Keep code small and readable. Don't over-engineer: no frameworks we don't need, and no abstractions before the second use.
5. **Keep durable notes.** Maintain these files and update them as we go:
   - `CLAUDE.md`: project rules, stack, how to run and test, and the current milestone. It also has an `@docs/BRIEF.md` import line so this brief loads in every session.
   - `docs/DECISIONS.md`: every design decision we made in a grill session, one short ADR-style entry each (context → decision → why → trade-off).
   - `docs/learning/NN-<topic>.md`: my learning notes per concept, written as described in Part 2.
   - `docs/PROGRESS.md`: a milestone checklist with status.
6. **Environment.**
   - I'm on **Windows 11 with PowerShell**. Give shell commands in PowerShell syntax.
   - The workflow runner and the deployment environments need **Docker Desktop (WSL2 backend)**. Check that it's installed before Milestone 7, and tell me if it isn't.
   - **Windows traps for the Git oracle.** Git for Windows usually has `core.autocrlf=true`, which converts line endings before hashing, so hashes won't match. Therefore:
     - Scratch repos set `git config core.autocrlf false`.
     - Oracle hashing uses `git hash-object --no-filters`.
     - `tgit` reads and writes files in **binary mode**.
     - Windows has no exec bit, so tree entries default to mode `100644`.
7. **Use subagents for lookups only** (docs, reading reference source code). Planning, edits, and final checks stay in the main session.
8. **Correct me.** If I state something wrong, say so plainly and explain the correct mechanism. This brief deliberately lists misconceptions I may hold (Part 3C).
9. **The workflow YAML grammar is TBD.**
   - We will design it together later; don't invent the full syntax up front.
   - Until then, use the minimal subset we agree on in the kickoff grill.

---

## Part 1 — The final product

TinyForge is a self-hosted platform with four subsystems that build on each other:

```
 ┌───────────────┐   push/fetch   ┌──────────────────────────┐   events   ┌──────────────────┐   deploy   ┌──────────────────────┐
 │  tgit (CLI)   │ ─────────────▶ │  Forge server (web/API)  │ ─────────▶ │ Workflow engine  │ ─────────▶ │ Environments (CD)    │
 │ our own Git   │ ◀───────────── │ repos · PRs · reviews ·  │ ◀───────── │ runners in Docker│            │ dev → qa → uat → prod│
 └───────────────┘                │ branch protection        │  statuses  └──────────────────┘            └──────────────────────┘
                                  └──────────────────────────┘
```

### 1.1 `tgit`: our own distributed version control system

A command-line tool that stores project history the way Git does. It is **byte-compatible with Git's loose-object format**, so real `git` can read what we write. That compatibility is our correctness oracle.

- `.tgit/` mirrors the layout of `.git/` (`HEAD`, `refs/`, `objects/`).
- Real Git is pointed at it explicitly, e.g. `git --git-dir=.tgit cat-file -p <hash>` and `git --git-dir=.tgit fsck`.

**Storage model (content-addressable object store):**
- **blob**: the contents of one file.
- **tree**: a directory listing of (mode, name, hash) entries that point to blobs and other trees.
- **commit**: points to one root tree, plus 0..n parent commits, author, committer, timestamp, and message.
- **Object IDs**: each object is stored as `"<type> <size>\0<content>"`, hashed (SHA-1, as Git does by default), zlib-compressed, and saved at `.tgit/objects/ab/cdef…`.
  - Identical content gives the same hash, so the same file is stored once.
  - Changing anything changes the hash, so history is tamper-evident.

**History is a graph:**
- Commits form a **DAG** (directed acyclic graph). It's not a simple chain, because a merge commit has 2 parents.
- "Going back to an earlier state" means moving a ref or checking out an older commit, then rebuilding the working directory from that commit's tree. Old snapshots are never lost; they are reachable by hash.

**Refs and HEAD:**
- A **branch** is just a file containing a commit hash (`.tgit/refs/heads/main`).
- **HEAD** points to the current branch (symbolic ref), or to a commit (detached).

**Index (staging area):**
- A file listing the path → blob hash entries that the next commit will contain.

**Commands to build:**
- Plumbing first: `hash-object`, `cat-file`, `write-tree`, `commit-tree`, `update-ref`, `ls-files`.
- Porcelain on top: `init`, `add`, `commit`, `status`, `log` (with `--graph`), `branch`, `checkout`/`switch`, `diff`, `merge`, `reset`.
- Remote commands: `clone`, `fetch`, `push`, `pull`.

**Diff:** a line-based diff using the **Myers algorithm** (shortest edit script). Output is in unified hunks.

**Merge:**
1. Find the **merge base**: the lowest common ancestor of the two commits in the DAG.
2. If one branch contains the other, do a **fast-forward**.
3. Otherwise, do a **three-way merge** (base vs ours vs theirs), file by file and then hunk by hunk.
   - Changes that don't overlap merge automatically, **even inside the same file**.
   - A **conflict** happens only when both sides changed the same **or adjacent** lines of the same file differently, or with things like modify/delete. Git treats touching hunks as a conflict too. Conflicts are written with `<<<<<<< / ======= / >>>>>>>` markers, and the merge stops until a human resolves them.
4. The result is a merge commit with 2 parents.

**Remotes:**
- The client talks to the Forge server over HTTP.
- Start with a simple "send me the objects I'm missing" protocol: walk the DAG from the wanted tips, stopping at haves.
- Packfiles and delta compression come later, as stretch goals.
- `push` is rejected if it isn't a fast-forward, unless forced.

### 1.2 Forge server: collaboration (the "GitHub" part)

A web app plus REST API that hosts bare repositories and adds collaboration on top:

- **Users and auth:** sign-up and login (simple sessions/tokens; this is for learning, not production security).
- **Repositories:**
  - Create and browse: file tree, file view, commit history, commit diff, and branches.
  - Collaborators with roles (read/write/admin).
- **Pull requests:**
  - Open a PR from `feature-branch` → `main`.
  - The PR page shows commits, the combined diff, and the **mergeability status** (clean / conflicts / behind base).
- **Code review:** line comments on the diff, general comments, and the review states approve / request-changes.
- **Branch protection on `main`:**
  - No direct pushes.
  - Merges require N approvals **and** all required status checks green.
  - Optionally require the branch to be up to date with base.
- **Merging a PR:** merge commit (and optionally squash). This runs our own `tgit` merge logic on the server.
- **Events:** every push, PR open/update/merge, and so on emits an event onto an internal event bus. Events can also be delivered as **webhooks**.
- **Issues** (stretch goal): basic issue tracker linked from PRs.

### 1.3 Workflow engine: automation (the "Actions" part)

Developers define **custom workflows** as YAML files committed in the repo at `.tinyforge/workflows/*.yml`.

- **Triggers:**
  - `push` (optionally filtered by branch).
  - `pull_request` (opened/synchronized).
  - `schedule` (cron expression).
  - `workflow_dispatch` (manual button).
- **Model:**
  - A workflow → **jobs** (may depend on each other with `needs`, forming a DAG) → **steps** (shell commands).
  - Each job runs on a **runner** inside a fresh **Docker container**, using an image the job specifies.
  - The engine checks out the exact commit that triggered the run.
- **Execution flow:**
  1. Event arrives → match against workflow triggers → enqueue jobs.
  2. A runner picks up a job and runs its steps, streaming logs back.
  3. The job ends with a status of success/failure.
- **Feedback loop:**
  - Results are posted as **status checks** on the commit/PR. Branch protection uses them to allow or block the merge.
  - The UI shows runs, jobs, and live logs.
- **Extras (stretch goals):** secrets (masked in logs), artifacts (e.g. a built image or model file), and caching.
- **CI defined:** CI is the workflow that runs on every push and PR. It builds the project, runs all tests, runs linters/formatters, and does a test merge with `main` to detect conflicts early.

### 1.4 Continuous Delivery / Deployment

- **Environments:** `dev`, `qa`, `uat`, `prod`, each a separate Docker container (or compose stack) on my machine, with its own config.
- **Pipeline:** on merge to `main`, do these steps in order:
  1. Build a versioned Docker image, tagged with the commit hash.
  2. Deploy it to **dev** automatically.
  3. Promote the *same image* to **qa**, then **uat**, after their checks pass.
  4. Deploy to **prod**.
- **Two modes we will both support and compare:**
  - **Continuous delivery:** prod deploys require a **manual approval gate** from an authorized user.
  - **Continuous deployment:** prod deploys happen automatically once all checks pass.
- **Deployment records:**
  - Every deployment records which commit/image is running in which environment.
  - **Rollback** means redeploying the previous recorded image.
- **Health check:** after each deploy, a smoke test runs. A failure marks the deploy failed, and can trigger an automatic rollback.

### 1.5 Acceptance scenario: the end-to-end demo that defines "done"

A small **data-science project** (e.g. a Python package that cleans a CSV, trains a simple model, and serves predictions over HTTP) has 3 stories (A, B, C):

1. **P1 takes story A.**
   - P1 creates `feature/story-a` from `main` (never touching `main` directly), writes code **plus tests**, pushes, and opens a PR.
   - CI runs automatically on the PR: build, tests, lint, and a mergeability check.
   - P2 reviews and approves. Checks are green, so the PR merges.
2. **P2 takes story B.**
   - P2 branched from the *old* `main` and edited **the same file as P1, in the same lines**.
   - P2's PR shows **"conflicts"**, and merging is blocked.
   - P2 pulls the latest `main`, resolves the conflict locally with `tgit merge` and the conflict markers, pushes again, CI re-runs, and the PR merges.
3. **P3 takes story C** and edits a *different part* of the same file, separated from the other changes by at least a few unchanged lines. The PR merges **without conflicts**, which proves the three-way merge works at hunk level.
4. **CD on each merge to `main`:**
   - image built → dev → qa → uat → (approval) → prod.
   - Then deploy a deliberately broken build and show the smoke test failing and the **rollback**.
5. **Scheduled trigger:** a scheduled workflow (e.g. nightly) retrains the model and runs data-validation tests.
6. **Timeline:** `tgit log --graph` and the Forge UI show the full branch/merge DAG of everything above.

When this scenario runs end to end, TinyForge is done.

### 1.6 Milestones (suggested order; each one ends with a stop + grill)

| # | Milestone | Learn | Proof it works |
|---|---|---|---|
| M0 | Setup: repo, stack, test runner, `CLAUDE.md` | tooling | tests run |
| M1 | Object store: blob/tree/commit, `hash-object`, `cat-file`, `write-tree`, `commit-tree` | content addressing, hashing, zlib | real `git cat-file -p` reads our objects; hashes match `git hash-object` |
| M2 | Index, `add`, `commit`, refs, HEAD, `log`, `branch`, `checkout`, `status` | staging, refs, DAG walk | same commit hashes as real Git for the same inputs/timestamps |
| M3 | Myers diff + `diff` | edit distance, LCS | same edit-script length as `git diff --no-indent-heuristic`; hunk boundaries may legitimately differ |
| M4 | Merge base, fast-forward, three-way merge, conflicts | LCA in a DAG, 3-way merge | conflict and clean-merge fixtures behave like real Git |
| M5 | Forge server + `clone`/`fetch`/`push` | bare repos, object negotiation | clone a repo from our server with `tgit` |
| M6 | Web UI: browse repos, PRs, reviews, mergeability, branch protection | collaboration model | blocked merge on conflicts / missing approval |
| M7 | Workflow engine: YAML subset, triggers, queue, Docker runner, logs, status checks | event-driven automation, containers | PR shows a red/green check from a real run |
| M8 | CD: image build, environments, promotion, approval gate, rollback, smoke tests | delivery vs deployment | the full 1.5 scenario, including rollback |
| M9 | Stretch: packfiles/deltas, webhooks, secrets, artifacts, squash merge, issues | — | — |

---

## Part 2 — Research method: learn the mechanism before building it

For **every** concept in a milestone, run this loop with me. Write the result into `docs/learning/NN-<topic>.md`.

1. **Predict.**
   - Before showing anything, ask me how I think it works. One or two sentences from me is enough.
   - Don't correct me yet.
2. **Observe the real thing.**
   - Make a scratch repo in a temp folder and have me run real Git commands that expose the internals. Examples:
     - `git hash-object`, `git cat-file -t / -p`, `git ls-files --stage`
     - `git rev-parse HEAD`, `git merge-base A B`, `git log --graph --oneline --all`
     - Listing `.git/objects`, reading `.git/HEAD` and `.git/refs/heads/*`
     - Decompressing an object with a 3-line script to see its raw bytes
   - For the Forge and Actions parts, look at how a real workflow file, PR, status check, and deployment environment behave.
3. **Read primary sources.** Point me at the specific section, not just the site:
   - *Pro Git*, chapter 10 "Git Internals" (objects, refs, packfiles, transfer protocols).
   - Git's own docs: `gitformat-index`, `gitrevisions`, `git-merge-base`, `git-merge` (merge strategies), the protocol docs.
   - Eugene Myers, "An O(ND) Difference Algorithm and Its Variations" (1986), for diff.
   - Open-source forges to read for architecture: **Gitea / Forgejo** (the PR, review, and branch-protection models).
   - Workflow engines: the GitHub Actions workflow-syntax docs, and **nektos/act** (runs Actions-style workflows locally in Docker), for how a runner maps jobs to containers.
   - "Build your own Git" style write-ups, for comparing approaches *after* we've designed ours.

   Use a subagent for the lookup, and give me a short summary with links. Don't paste whole pages.
4. **Explain it back.** Summarize the mechanism in plain language, and include:
   - The core **data structure**.
   - The core **algorithm**, with its complexity.
   - The **invariant** that makes it correct.
   - A small ASCII diagram (e.g. the commit DAG before and after a merge).
   - Where my prediction from step 1 was right or wrong.
5. **Build the minimum.** Implement the smallest version that passes tests, and **verify against real Git** wherever possible:
   - Same object hashes.
   - `git fsck` passes on our repo.
   - Same merge base.
   - Same conflict/no-conflict outcome.
6. **Break it on purpose.** Try one edge case or failure and see what happens. Examples: corrupt an object, delete a ref, make a merge with two merge bases, or start a workflow whose Docker image doesn't exist.
7. **Grill.** Run a short concept grill (Part 3B) before we close the topic.

Each learning note should have these sections: *My prediction · What we observed · How it really works · Key data structure & algorithm · Gotchas · Open questions*.

---

## Part 3 — Grill-me protocol

"Grill me" means **you interrogate me**. The goal is to expose gaps in my understanding and force decisions, not to lecture.

**Rules for every grill:**
- Ask **one question at a time**, then **wait** for my answer. Never ask a batch of questions.
- **Never reveal the answer before I attempt it.** If I say "I don't know", give me a hint first. Explain only if I'm still stuck after the hint.
- After each answer, give a short verdict (✅ right / 🟡 partly / ❌ wrong) and the precise correction. Then ask a follow-up that goes one level deeper, or move on.
- Start easy and get harder. Mix "what", "why", and "what happens if…" questions. Include at least one question where I have to **predict the output of a command** or **draw the DAG** in ASCII.
- Use plain-text questions for concepts. Use the multiple-choice question tool **only** for discrete design decisions (e.g. choosing a language).
- End with a scorecard: topics solid / topics shaky. Add the shaky ones to `docs/PROGRESS.md` as "revisit".

### 3A — Kickoff grill (before any code): decisions and scope

Interrogate me until we have a shared, written answer to each of these. Record each one in `docs/DECISIONS.md`.
1. **Stack:** language(s) for `tgit`, the server, and the runner; web framework; database; frontend approach. Recommend one option with reasons, but let me choose.
2. **Who writes the code:**
   - Do I implement the core algorithms (hashing, diff, merge base, three-way merge) while you review?
   - Or do you implement them while I review and explain them back?
   - Or a mix, decided per milestone?
3. **Git compatibility:** stay byte-compatible with Git's object format (my recommendation: yes, because it gives us a free oracle) or design our own?
4. **Scope cuts:** what's out of scope for v1? Examples: packfiles, rebase, submodules, real auth security, multi-machine runners.
5. **Workflow YAML:** the minimal subset for M7 (we'll extend it together later).
6. **Environments:** how dev/qa/uat/prod are represented locally (separate containers? compose projects? ports?), and whether prod uses delivery (approval gate) or deployment (automatic).
7. **The demo project:** what the data-science project actually does, and what its tests check.
8. **My current level:** ask 3–4 quick questions to calibrate how deep to go (Git usage, data structures, HTTP/REST, Docker).

### 3B — End-of-milestone / concept grill

5–8 questions on what we just built. They must include:
- one "explain in your own words" question
- one "predict the output" question
- one "what breaks if…" question
- one question tying the topic back to the 1.5 acceptance scenario

### 3C — Known misconceptions to probe

I wrote my initial idea quickly and may believe some of these. Ask questions that test each one when its topic comes up. Don't just tell me the answers.
- "If two developers change **the same file**, there's a conflict." *(Reality: only changes to overlapping or adjacent lines conflict. Separated hunks in the same file merge automatically.)*
- "A conflict creates an **issue**." *(Reality: it's a merge conflict that blocks the merge until it's resolved. Issues are a separate tracker feature.)*
- "Version history is a **list** of versions." *(Reality: it's a DAG of snapshots, not diffs. Merge commits have two parents.)*
- "Git stores **diffs** between versions." *(Reality: loose objects are full snapshots. Deltas show up only as a packfile storage optimization.)*
- "Automation can **avoid** conflicts entirely." *(Reality: it can **detect them early** with mergeability checks, required-up-to-date branches, and small frequent PRs. A human still resolves them.)*
- "CD means deploying straight to prod." *(Reality: continuous **delivery** keeps a manual gate before prod, while continuous **deployment** removes it. Know which one you're building.)*
- "Code-style review must be manual." *(Reality: linters and formatters in CI automate style checks. Human review is for design, correctness, and readability.)*
- "Docker removes all environment differences." *(Reality: it pins the runtime and dependencies, but config, data, secrets, and external services still differ per environment.)*

---

**Start now:** confirm you've read this brief in 3–4 lines, then begin the **kickoff grill (3A)** with question 1. One question at a time.
