# 09 — Three-way merge and conflicts

## My prediction
One person changes line 5, another changes line 7, and nobody touches line 6. You said: **clean merge**. Right.

## What we observed
Real Git 2.56.1 on Windows, in scratch repos:

1. **Lines 5 and 7 changed: clean.** Lines 5 and 6 changed: **conflict**, although nobody changed the same line.
2. **After a conflict, the index holds three entries for the file**, numbered 1, 2 and 3 (`git ls-files -s`).
3. **After the fix, the commit has two `parent` lines** (`git cat-file -p HEAD`).
4. **A plain `git merge` doesn't use the Myers diff**, but another one called histogram. On ordinary files the results are the same.

## How it really works
**Why three versions?** Say our file has `price = 99` and theirs has `price = 10`. Who changed it? With two versions you can't tell. The merge base is the referee:

| Base | Ours | Theirs | Result |
|---|---|---|---|
| 10 | 99 | 10 | 99: only we changed it |
| 10 | 10 | 50 | 50: only they changed it |
| 10 | 99 | 99 | 99: the same change |
| 10 | 99 | 50 | **conflict**: a person decides |

The same table is used twice: first for whole files, by comparing hashes, then for groups of lines inside a file that both sides changed.

**What `tgit merge story-b` does:**

1. Find the merge base (note 08).
2. **Base = theirs?** `Already up to date.`
3. **Base = ours?** Our branch hasn't moved, so its label slides forward. This is a **fast-forward**, with no new commit.
4. **Otherwise** use the table for every file. If there is no conflict, make a commit with two parents.

**Inside a file:**

1. Diff base against ours, and base against theirs.
2. Changes that overlap or **touch** go into one group. At least one unchanged line keeps two groups apart.
3. A group from one side only: take it. From both sides: take it if the result is the same, else it's a conflict.
4. Lines that the two sides of a conflict share are moved out of it. Conflicts with 3 or fewer lines between them become one.

**A conflict on disk:**

```
<<<<<<< HEAD
price = 99
=======
price = 50
>>>>>>> story-b
```

**A conflict in the index:**

```
100644 <hash> 1   app.py     base     price = 10
100644 <hash> 2   app.py     ours     price = 99
100644 <hash> 3   app.py     theirs   price = 50
```

While these are there, `commit` refuses. `tgit add app.py` replaces the three by one normal entry: that is what "resolved" means.

**What waits for you:** `.tgit/MERGE_HEAD` holds their commit, which becomes the second parent. `.tgit/MERGE_MSG` holds the message. After the commit both must go: if `MERGE_HEAD` stayed, the next commit would get a second parent that it never merged. So whatever moves the branch clears up a finished merge first.

- **Finish:** fix the file, `tgit add app.py`, `tgit commit --no-edit`.
- **Give up:** `tgit merge --abort`.

```
      A                 A
     /                 / \
o ---       becomes   o   M      M's first parent is A (ours),
     \                 \ /       its second parent is B (theirs)
      B                 B
```

## Key data structure & algorithm
- **Structure:** a list of regions, each saying "these lines of ours stand where theirs has those lines", and whose to take.
- **Algorithm** (`src/tgit/merge.py`): two diffs, sort all changes by their place in the base, group them in one pass, then narrow and join the conflicts. **Cost:** almost all of it is the diffs. 10,000 lines with 100 edits on each side took 0.05 s.
- **Order of work** (`src/tgit/operations.py`): work out the whole result, check that nothing would be lost, then change files, then the index, and the branch last.
- **Invariant:** every line that either side added ends up in the result or between markers. If both sides are swapped, the same merges are clean.

## Gotchas
- **`diff` hunks aren't merge groups.** Changes to lines 5 and 7 share one `@@` block, because `diff` shows 3 lines around each change. They still merge.
- **A clean merge can still be wrong.** One side renames a function and the other adds a new call to the old name, somewhere else. No line clashes, but the program breaks. That is why tests run on the merged result (M7).
- **`add` doesn't look for markers.** If you add a file that still has `<<<<<<<` in it, it gets committed like that. Git does the same.
- **Changed on one side, deleted on the other** is a conflict too. No markers are written: the changed version stays in the folder, and you keep it or delete it.
- **Differences from Git** are listed in ADR-014.

## Open questions
To be filled in at the M4 grill.
