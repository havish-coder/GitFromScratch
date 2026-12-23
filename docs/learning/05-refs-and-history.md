# 05 — Refs, HEAD, commit and log

## My prediction
Not given: you asked to build straight away on 2026-12-22.

## What we observed
Real Git 2.56.1 on Windows, in scratch repos:

1. **`update-ref` with a short name writes a file in `.git`, not a branch.** `git update-ref main <hash>` creates `.git/main`, not `refs/heads/main`.
2. **Branch names clash like folders.** With a branch called `feature`, `git branch feature/a` fails: `fatal: cannot lock ref 'refs/heads/feature/a': 'refs/heads/feature' exists`, exit 128. The reverse fails too.
3. **An empty message leaves the branch alone.** `git commit -m ""` prints `Aborting commit due to empty commit message.` on stderr and exits 1. The branch file does not change.
4. **`git log` orders by committer date.** It shows the newest committer date first. Equal dates keep the order they were found. Checked with `git log --oneline` on random histories.
5. **Short hashes grow.** `git log --oneline` shows 7 hex digits. It shows more if any stored object, even a blob, starts the same way.

## How it really works
Two kinds of small file hold the pointers.

- `HEAD` holds either `ref: refs/heads/main` (you are on a branch) or one commit hash. A hash means "detached": HEAD points at a commit, not at a branch.
- A branch file, such as `refs/heads/main`, holds one commit hash and a newline.

```
.tgit/HEAD             ref: refs/heads/main
.tgit/refs/heads/main  69de2b17c61500ad10f0ae0f0279fb11f94e5120
                                 |
                                 v
  commit 69de2b1 ---parent---> commit 1de0e8f (root: no parent)
```

Real tgit output from our demo: the first commit printed `[main (root-commit) 1de0e8f] First version`, and the second printed `[main 69de2b1] Improve cleaning`. `refs/heads/main` now holds `69de2b17c61500ad10f0ae0f0279fb11f94e5120`.

`commit` (in `src/tgit/history.py`) takes the locks `index`, then `HEAD`, then the branch file. Then it reads the index, writes the tree, stores the commit, and moves the branch file last. So the branch never names a missing commit.

A lock is a file named `<name>.lock`, created exclusively, so only one process can create it. The new content goes into the lock, which is then renamed over the real file. If a lock already exists, tgit says `fatal:` and leaves it alone.

`log` starts at HEAD and follows parent links. It prints each author date in the author's own time zone.

## Key data structure & algorithm
- **Refs:** text files holding one hash. **Commit:** tree, parents, author, committer, message.
- **`log` (`walk`):** a priority queue (a heap) keyed by committer time, plus a `seen` set. Each commit is read once. **Cost:** O((commits + parent links) × log heap size).
- **`resolve`:** tries HEAD, then an exact branch name, then a full hash, then a prefix of 4 or more hex digits. A prefix is looked up in one folder, `objects/ab/`.
- **`commit`:** costs the size of the index, plus the tree build. It names the parent and does not walk history.
- **Invariant:** a ref always names a stored commit. The branch moves only after the commit is stored. Locks are always taken in one order.

## Gotchas
- **Stricter, branch names:** tgit refuses `@` (Git allows it), 40-hex names, names starting `refs/` or `heads/`, names Windows cannot hold, and names that differ only in case from an existing one.
- **Stricter, `update-ref`:** it accepts only `HEAD` and `refs/heads/<name>`, pointing at a full hash of an existing commit. It cannot delete. This avoids the trap in observation 1.
- **Stricter, ambiguity:** if a name is both a branch and a matching hash prefix, tgit says `fatal: ambiguous`. Git warns and uses the branch.
- **Stricter, `packed-refs`:** tgit refuses this file, which Git writes after `gc`.
- **Stricter, `log`:** it refuses an `encoding` header and dates outside its range.
- **Differs, `commit` output:** tgit prints only the first summary line. Git also prints file counts, which come with M3. "Nothing to commit" is one line in tgit; Git prints its full status text.
- **Differs, `-m` and identity:** tgit accepts one `-m` only, and reads the identity only from `GIT_*` variables, never from config.
- **Stricter, unfinished switch:** while a `switch` is stopped halfway, `commit` and `update-ref` are refused until you finish it (see note 06).
- **Stale lock:** after a crash, `main.lock` stays and blocks commits. Delete it by hand once nothing is running.

## Open questions
To be filled in at the M2 grill.
