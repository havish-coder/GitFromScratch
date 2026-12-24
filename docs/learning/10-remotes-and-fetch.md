# 10: Remotes and fetch

## My prediction
(not asked yet)

## What we observed
Real `tgit` against our own server. Ada pushed two commits, Bob cloned:

```
$ tgit clone http://127.0.0.1:8010/ada/shop bob
$ tgit branch -r
  origin/HEAD -> origin/main
  origin/main
```

Ada then pushed a third commit, which changed only `app.py`:

| Bob runs | `main` | `origin/main` |
|---|---|---|
| (before) | ee5e634 | ee5e634 |
| `tgit fetch` | ee5e634 | 1a1aa4c |
| `tgit pull` | 1a1aa4c | 1a1aa4c |

Only 3 objects had to travel (one blob, one tree, one commit), although the history reaches 10.

Ada deleted branch `x` on the server:
- plain `tgit fetch`: Bob still sees `origin/x`.
- `tgit fetch --prune`: `- [deleted]  (none) -> origin/x`.

## How it really works
**The plain rule:** `fetch` brings the missing objects, then moves your `origin/...` labels. Your own branches and files stay.

- **Remote:** a short name (`origin`) for a server address, written in `.tgit/config`.
- **`origin/main`:** a label in `.tgit/refs/remotes/origin/main`. It says where `main` was on the server when we last looked.
- **Want:** the server's branch tips that we don't have yet.
- **Have:** the tips of our own labels: branches, remote branches, a detached HEAD.

```
Bob                                         server
 |-- GET refs ------------------------------>|
 |<------------- main = 1a1aa4c -------------|
 |-- want 1a1aa4c, have ee5e634 ------------>|
 |<------------- stream: 3 objects ----------|
 |  check all, store, THEN move origin/main
```

**Clone and pull are combinations:**

| Command | Made of |
|---|---|
| `clone` | `init` + add remote `origin` + `fetch` + make `main` with its upstream + check out |
| `pull` | `fetch` + `merge` of the upstream branch |

## Key data structure & algorithm
**The stream:**

```
"TGITOBJ1\n"
[20 bytes hash][4 bytes length][the object as stored]   repeated
[20 zero bytes][4 bytes: how many records]
```

- Each object comes after the objects it names: blobs, tree, commit; parents before children.
- A stream without its end is incomplete and is refused.

**What to send:** reachable(wants) minus reachable(haves) (`src/tgit/transfer.py`, `missing`).

**Receive in two passes:** first check everything and store nothing, then store.

**Invariant:** a branch only ever names a commit whose whole history is stored. So objects come first and labels move last.

**Cost:** finding what is missing walks both histories, O(objects + links). It grows with the whole history, not with the change. That is fine at our size.

## Gotchas
- A plain `fetch` keeps the label of a deleted branch. An old `origin/x` can also block a new branch `x/y`; `--prune` fixes that.
- `tgit branch -a` does not exist. Use `branch` and `branch -r`.
- The received stream goes to a temp file inside `.tgit` first.
- `pull` refuses early (detached HEAD, no upstream, open merge). Git fetches first.
- Real `git clone` can't talk to our server: the stream is our own format.

## Open questions
- What does `fetch` change on your computer?
- After `fetch`, why does your `main` not move?
- What can `origin/main` be wrong about?
- Bob has no network after a `fetch`. What can he still do?
- Why do objects travel before labels move?
- How does `tgit` decide which objects to send?
