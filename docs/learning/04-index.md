# 04 — The index

## My prediction
Not given: you asked to build straight away on 2026-12-22.

## What we observed
Real Git 2.56.1 on Windows, in scratch repos:

1. **The index sorts by plain path bytes.** With files `a-b`, `a.b`, `a/x` and `a0`, `git ls-files --stage` lists `a-b`, `a.b`, `a/x`, `a0`. A tree would put the folder `a` before `a0`. The same names get two different orders.
2. **Git does not check the index checksum in everyday commands.** Corrupt the last 20 bytes of `.git/index`. `git ls-files`, `git status`, `git add` and `git write-tree` still run. Only `git fsck` fails, with `index file corrupt`.
3. **A wrong path can do nothing and exit 0.** `git add a.txt/`, where `a.txt` is a file, adds nothing and prints nothing.
4. **A missing blob stops `write-tree`.** Delete one blob from `objects/`, then run `git write-tree`. It exits 128 with `invalid object`.
5. **A lock file blocks writers, not readers.** Create `.git/index.lock` by hand. `git add`, `git commit` and `git write-tree` exit 128. `git ls-files` still works.

## How it really works
The index (also called the staging area) is a list. For each path, it holds the blob that the next commit will contain. It sits between the working folder and the trees:

```
files on disk          index (flat, sorted)           trees
a.txt --- add --->     a.txt -> blob 3e..   --+
a/x   --- add --->     a/x   -> blob 9a..   --+--- write-tree --->  root: a.txt, a/
                                                                      a/: x -> blob 9a..
```

`add` stores each file as a blob, then writes the list again. `write-tree` reads only the index. So an edit made after `add` is not in the next tree until you `add` it again.

The file is Git's version 2 format: a header, one entry per path, then a SHA-1 (a 20-byte fingerprint) of everything before it. Entries are padded with NUL bytes (zero bytes) to a multiple of 8.

`add` (in `src/tgit/index.py`) takes `index.lock` before it reads the index, so no other writer's change is lost. It checks every argument first, then writes the new file to the lock and renames it over `index`. The rename is all or nothing.

## Key data structure & algorithm
- **In memory:** a dictionary from path to an entry (blob name, size, two times).
- **On disk:** the same entries, sorted by path bytes, plus the checksum.
- **Cost:** `add` hashes the bytes of the added files, then sorts the n entries (n log n). `ls-files` reads the n entries once. `write-tree` checks each blob, then writes one tree per folder.
- **Invariant:** one entry per path, sorted by path bytes, and no path is both a file and a folder. The checksum matches. A crash before the rename leaves the old index whole.

## Gotchas
- **Stricter, on read:** tgit refuses a bad checksum, unsorted or repeated paths, an assume-valid flag, a conflict stage (until M4), a version other than 2, and any mode other than 100644.
- **Stricter, names:** tgit refuses `..`, `.git`, `.tgit`, `\`, `:`, Windows reserved names, and `git~1` or `tgit~1`. Names differing only in case (`README`, `readme`) are refused too, because Windows cannot hold both.
- **Stricter, other cases:** a nested repository is `fatal:` (Git adds it with a warning). `tgit add` with no arguments is `fatal:` (Git exits 0).
- **Stricter, unfinished switch:** while a `switch` is stopped halfway, `add` is refused until you finish it (see note 06).
- **Differs, `.gitignore`:** tgit has no `.gitignore` support. `add .` adds ignored files too. This is a recorded exception: tgit stores every file as it is.
- **Differs, extensions:** tgit skips unknown uppercase extensions silently. Git prints a warning.
- **Differs, messages:** the lock message is tgit's own text. Git's differs. Both exit 128.

## Open questions
To be filled in at the M2 grill.
