# 06 — status, switch and checkout

## My prediction
Not given: you asked to build straight away on 2026-12-22.

## What we observed
Real Git 2.56.1 on Windows, in scratch repos:

1. **`status --porcelain` order.** Tracked files come first, then untracked ones, each in byte order.
2. **An edit that already equals the target is refused, unstaged.** Staged, Git accepts it.
3. **Git loses work in two cases.** A staged new file `f` vanished, with its index entry, when the target had a folder `f/`. A staged `readme` lost its working copy when the target had `README`. Git also wrote outside the repo through a junction (a Windows folder link).

## How it really works
"Index" means the staging area: the list of files the next commit will hold. "Blob" means the saved content of one file. "Target" means the commit you switch to.

**`status` makes three comparisons, one per path:**
1. **HEAD against the index** ("staged"). The first column shows `A` (added), `M` (changed) or `D` (deleted).
2. **The index against the folder** ("not staged"). The second column shows `D` (file gone), `M` (different content) or a space. tgit hashes the file to compare. It never trusts stored sizes or times.
3. **Only in the folder** ("untracked"), shown as `??`.

**`switch` decides for each path.** It compares HEAD's version, the index, the folder file and the target. The first row that fits wins:

| Situation | What happens |
|---|---|
| HEAD = target | leave it |
| index = target | leave it (refused if an untracked file sits where the target has none) |
| index = HEAD, folder file = target | adopt: the index takes the target; the file stays |
| index = HEAD, folder file = index or missing | delete or write the file; the index takes the target |
| anything else | refuse; nothing changes |

tgit checks the whole plan first. Then it changes files, writes the index, and writes HEAD last.

`switch` takes only a branch name. `checkout` also takes a commit, and then HEAD is detached: it names a commit, not a branch.

**Where tgit refuses and Git goes on:** the data-loss cases above. tgit refuses them and changes nothing.

**Where tgit accepts and Git refuses:** a file that already equals the target. tgit adopts it.

## Key data structure & algorithm
- **Four maps** from path to blob: HEAD, index, folder, target. The folder's hashes are worked out fresh each time.
- **Cost:** listing every file in the folder, plus hashing the tracked files. Untracked files are only listed, unless they are in the way.
- **Invariant:** a file is replaced or deleted only when it holds what HEAD and the index both hold. So the old content is always stored. If a switch stops, `.tgit/SWITCHING` says so until it is finished.

## Gotchas
**The mistake we made.** `switch` changes the files first, then the index, then HEAD. In our first version, a stop in between left a mess that our own message made worse. In one test, another program held the index file open. The folder already had story-a's files (`app.py: price = 99` and `extra.py`), but HEAD still said `main`. Running `switch` again was refused: tgit took those files for the user's own work and said "Commit or move them first." Following that advice put story-a's code on `main`.

We fixed it in two steps:
- **A file that already equals the target is accepted.** So running the same command again finishes the job.
- **`switch` leaves a marker while it isn't finished.** `.tgit/SWITCHING` holds the name of the target. It is written before the first change and deleted after HEAD is written. While it is there, tgit refuses `add`, `commit`, `update-ref` and any other switch, and tells you how to finish.

What it taught us: at first we only improved the messages, and tgit guessed from the files whether a switch had stopped. The checks kept finding cases where the guess was wrong. Writing the fact down was simpler, and it is always right. Git does the same with `.git/MERGE_HEAD` during a merge, which we will meet in M4.

## What can still go wrong
1. **A program that holds a file open, and allows deleting it,** can still write to that file after the check. That last write is lost.
2. **After a kill or a power cut,** delete the leftover `.lock` files, then run the same `switch` again.
3. **A junction created during the switch** is not caught.
4. **`switch -c x` stopped while HEAD is held open** can leave branch `x` behind.

## Open questions
To be filled in at the M2 grill.
