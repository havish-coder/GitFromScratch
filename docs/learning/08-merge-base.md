# 08 — Merge base

## My prediction
For the history below, you said the merge base is **D**. It is **C**.

## What we observed
Real Git 2.56.1 on Windows, and `tgit merge-base`, on the same history:

```
main:      A --- B --- C --- D
                  \     \
feature:           E --- M --- F       M merged main into feature
```

1. **Both answer C.** `main` holds A B C D. `feature` holds A B C E M F.
2. **Branches with nothing in common** give no output and exit code 1.
3. **There can be two merge bases.** `git merge-base --all` then prints both.

## How it really works
**Which commits does a branch have?** Start at its tip and follow the parents back. A merge commit has two parents, so you follow both.

| Commit | On main? | On feature? | Shared? |
|---|---|---|---|
| D | yes | no | no |
| C | yes | yes, through M | **yes** |
| B, A | yes | yes | yes |
| E, M, F | no | yes | no |

**The rule:** the merge base is a shared commit with no other shared commit built on top of it. B is shared too, but C is built on B, so B is out.

- **Why not D?** `feature` has never seen it.
- **Why not B, where feature started?** M brought C into `feature`. That moved the shared point from B to C.

**Why it matters.** A merge compares each side with the base to see what that side changed. With a base that is too old, changes that both sides already have would be looked at again, and could conflict again.

**Two bases.** If each branch merged an older commit of the other, two shared commits can be left, and neither is built on the other:

```
A --- X ------- m1      m1 = X merged with Y
 \      \     /
  \       \ /
   \      / \
    Y ------- m2        m2 = Y merged with X
```

Both X and Y are merge bases. tgit refuses to merge then (ADR-014).

## Key data structure & algorithm
- **Structure:** the commit graph (a DAG), read as two sets of hashes.
- **Algorithm** (`merge_bases` in `src/tgit/history.py`): walk all history of both tips, keep what is in both, and drop every shared commit that is a parent of another shared commit.
- **Cost:** O((commits + parent links) × log heap size). It reads the whole history of both branches. Git can often stop sooner.
- **Why looking at direct parents is enough:** the parents of a shared commit are shared too. So if a later shared commit is built on X, then so is one that has X as a direct parent.

## Gotchas
- **It isn't "where the branch was created".** Every merge between the two branches moves it forward.
- **Dates don't decide it.** A computer's clock can be wrong. tgit uses dates only to order the output when there are several bases.
- **Without `--all`** only the first base is printed, even if there are two.

## Open questions
To be filled in at the M4 grill.
