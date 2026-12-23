# 07 — diff

## My prediction
Not given: you asked to build M3 while you were away, on 2026-12-22.

## What we observed
Real Git 2.56.1 on Windows, in scratch repos:

1. **The two hashes on the `index` line name two complete files.** For `index b5ec587..cf16e28`, `git cat-file -p` printed a whole file each time (after `git add`).
2. **6 unchanged lines between two changes give one block of output; 7 give two** (`git diff --no-index`).
3. **Plain `git diff` isn't always the shortest.** For 8 lines against 4, it printed 12 changed lines; `git diff --minimal` printed 10.
4. **A missing final newline counts as a change.** `b` against `b` plus newline shows `-b`, `\ No newline at end of file`, `+b` (`git diff --no-index`).

## How it really works
**Git stores snapshots, not diffs.** Each version of a file is a complete blob (its saved content). `diff` compares two of them afresh each time.

```
old               new
price = 10        price = 99
tax = 2           tax = 2
print(price)      discount = 5
                  print(price)
```

An **edit script** says which lines to delete, insert or keep. The fewest edits here: one deletion, two insertions.

**The grid.** x = old lines used so far. y = new lines used so far.

- Right: delete an old line (costs 1).
- Down: insert a new line (costs 1).
- Diagonal: keep a line both files have (free).

```
            price = 10   tax = 2   print(price)
       x=0         x=1         x=2         x=3
y=0    START ----> o           o           o
                   |
price = 99         v
y=1    o           o           o           o
                     \
tax = 2                \
y=2    o           o           o           o
                               |
discount = 5                   v
y=3    o           o           o           o
                                 \
print(price)                       \
y=4    o           o           o           END
```

The shortest script is the cheapest path.

**The search.** Try d = 0, 1, 2... edits. Each time, note the furthest point (largest x) on each diagonal, numbered k = x - y. `_search`, run on all the lines, gave these (x,y):

```
      k=-3    k=-2    k=-1    k=0     k=1     k=2
d=0                           (0,0)
d=1                   (0,1)           (1,0)
d=2           (0,2)           (2,2)           (2,0)
d=3   (0,3)           (3,4)
```

- **d = 0:** the first lines differ, so no free step.
- **d = 1:** insert or delete one line.
- **d = 2:** from (1,0), insert: (1,1). `tax = 2` is in both, so step free to (2,2).
- **d = 3:** from (2,2), insert: (2,3). `print(price)` is in both: (3,4). END: stop.

**Why is this the shortest?** If 2 edits were enough, we would have stopped at d = 2. A point further back on the same diagonal can't finish with fewer edits, so the furthest is all we keep.

**Why every second diagonal?** Each edit changes k by exactly 1. So after 2 edits, k is -2, 0 or 2, never 1.

**The walk back.** The search finds only the number 3. For the lines, go back from END through the saved rows: (3,4), (2,2), (1,0), (0,0). Read forwards: delete, insert, keep, insert, keep.

**Preparation.** Before the search, `tgit diff` sets aside equal lines at the start and end, and lines only one file has (always changes). Here only `tax = 2` is left to search.

**Sliding.** A second `save()` is added. Two answers are equally short:

```
before sliding      after sliding
+import os          +import os
 load()              load()
+save()              save()
 save()             +save()
```

A run of changed lines may move down one line when its first line equals the line just below it: the text stays the same. So `+save()` can move and `+import os` can't. Moving up is the mirror image. tgit moves each run fully up, then fully down, and then back up to the last place where it lies beside a change in the other file, if there is one. Git does the same and shows the right-hand one too.

**From script to output:**

```
@@ -1,3 +1,4 @@
-price = 10
+price = 99
 tax = 2
+discount = 5
 print(price)
```

This is a **hunk**. `-1,3`: 3 old lines, from line 1. `+1,4`: 4 new lines, from line 1. Unchanged lines count in both.

Up to 3 unchanged lines (**context**) are shown on each side of a change. If two contexts touch or overlap, the changes share one hunk. So the limit is 3 + 3 = 6.

**What is compared:**

| Command | Old side | New side |
|---|---|---|
| `tgit diff` | index (staging area) | folder, tracked files only |
| `tgit diff --staged` | HEAD | index |
| `tgit diff A B` | commit A | commit B |

**Under `commit`,** the same script is counted, parent against new commit: ` 1 file changed, 2 insertions(+), 1 deletion(-)`. New and deleted files add a `create mode` or `delete mode` line.

## Key data structure & algorithm
- **Structure:** one row per d, with the furthest x on each diagonal.
- **Algorithm:** Myers (1986). At worst, time grows with (N + M) × d and memory with d × d (N, M: line counts). Similar files are fast.
- **Search invariant** (a rule that always holds): after round d, each row entry inside the grid is the furthest point d edits can reach there. Entries past the edge do no harm.
- **Script invariant:** without the `+` lines you get the old file; without the `-` lines, the new one.

## Gotchas
- **The shortest, up to 4,000 edits.** Git's default takes shortcuts much earlier, so its script and its counts under `commit` can be larger. Above 4,000 edits we search in parts: take the best path so far, then start again from there. The result is still right and often nearly the shortest. It can be much longer if a block of more than 4,000 lines has moved.
- **Ties.** Two scripts can be equally short, and Git may pick the other one. So a few diffs differ. (The last sliding step, back up beside a change in the other file, came with M4: the same diff decides where merges conflict.)
- **No renames.** tgit shows a deleted and a new file; Git says `rename from` / `rename to`. Finding renames is a separate, large feature.
- **One commit** (`tgit diff A`) is refused, to keep M3 small. Git compares it with the folder.
- **Slow:** a big file in a completely new order. 20,000 rows sorted another way took 22 s; 10,000 lines with 100 changed, 0.02 s. Why: twice the edits means four times the work, d × d.

## Open questions
To be filled in at the M3 grill.
