# 11: Push, and two people at once

## My prediction
(not asked yet)

## What we observed
Ada and Bob both committed on top of `1a1aa4c`. Ada pushed first. Then Bob:

```
$ tgit push
 ! [rejected]        main -> main (fetch first)
hint: Updates were rejected because the remote contains work that you do not
hint: have locally. ...                                              (exit 1)
$ tgit pull      Merge made.
$ tgit push      1617cc4..453af54  main -> main                      (exit 0)
```

Bob's own `tgit` refused here, before sending anything: the server's `main` was a commit he did not have.

Two raw pushes with the same `old`, sent together, 5 rounds: one got 200 and one got 409 `fetch first` every time, and `main` named the winner's commit. This did not prove that the two requests overlapped inside the server.

## How it really works
**The plain rule:** the server moves a branch only if it is still where you last saw it, and (without force) only forward.

**Fast-forward:** the new commit has the old one in its history.

```
ok:       A---B (old)---C (new)

refused:  A---B (old, on the server)
           \
            C (new)        moving to C would lose B
```

A push sends `branch, old, new, force` and then the missing objects. The server, in order:

1. Receives and checks the objects (not for a delete).
2. Answers "is it a fast-forward?" **before the lock**: two fixed hashes, so the answer can't change.
3. Takes the branch lock.
4. Compares the branch with `old` **under the lock**, then moves it.

**Why the second is refused, when both pushes reach the server** (P and Q both start from X):

```
P:   old=X new=P  --> lock, main is X, move to P, unlock       200
Q:   old=X new=Q  --> lock, main is P, not X, refuse           409 fetch first
```

**Two places refuse:**

| Who | Case | Message |
|---|---|---|
| client, before sending | not forward, and we don't hold `old` | `fetch first` |
| client, before sending | not forward, and we hold `old` | `non-fast-forward` |
| server | `old` is stale, **even with force** | `fetch first` (409) |
| server | not forward, no force | `non-fast-forward` (409) |
| server | delete the branch HEAD names | `deletion of the current branch prohibited` |

**Force and delete:**

```
$ tgit push --force                  + 668d3b6...13d02c5 main -> main (forced update)
$ tgit push --delete origin y        - [deleted]         y
$ tgit push --delete origin main     ! [remote rejected] main
```

Force only skips the fast-forward rule. The `old` check stays.

## Key data structure & algorithm
- **Structure:** a lock file beside the branch (`refs/heads/main.lock`). Only one writer can create it.
- **Algorithm:** compare-and-move (`src/forge/storage.py`, `push`; `src/tgit/refs.py`, `hold_branch`).
- **Cost:** the fast-forward walk is O(commits) and runs outside the lock. The lock is held only to compare, log and move.
- **Invariant:** a branch moves only from the place the sender last saw, checked under a lock, and only after its whole history is stored.

## Gotchas
What an interruption or a refusal leaves behind:

| What happened | Result |
|---|---|
| Half an object stream sent in a whole request | 422, nothing stored, branch unmoved |
| Whole stream, stale `old` | 409, branch unmoved, leftover objects stay (harmless) |
| Lock file left behind | 503 "busy" after waiting up to 5 seconds; `tgit` exits 128 |
| Server restarted | the leftover lock was removed, and the push worked |

- A real connection dropped in mid-push was **not** tried.
- A `[rejected]` push exits with 1. A `fatal:` exits with 128.

## Open questions
- What happens to the second of two simultaneous pushes?
- Why is checking "is it a fast-forward?" not enough on its own?
- Why can the fast-forward question be answered before the lock, but not the `old` comparison?
- What could `--force` destroy, and what still protects you?
- The server dies just before the branch moves. What is on disk?
- In the story of Ada and Bob, what must the loser do, step by step?
