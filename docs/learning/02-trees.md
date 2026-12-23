# 02 — Trees

## My prediction
Not given: I asked to finish M1 without stopping.

## What we observed
Real Git, in a scratch repo:

- Entries sort in this order: `foo-bar`, `foo.txt`, `foo` (a folder), `foo0`.
- An empty folder is not recorded at all. Git has no entry for it.
- An empty root tree gives the name `4b825dc642cb6eb9a060e54bf8d69288fbee4904`.

## How it really works
A tree is a directory listing. Each folder becomes one tree object. Each entry in a tree points to either:

- a blob (a file), or
- another tree (a subfolder).

Each entry holds three things: a mode, a name, and the 20-byte hash of the object it points to. Names live in trees, not in blobs. So renaming a file makes a new tree, but no new blob.

Trees are built bottom-up. A parent tree needs the hashes of its children, so the children must be written first. `write_tree` in `src/tgit/objects.py` does this.

When one file changes, only the trees on the path from that file up to the root change. Every other tree keeps its hash.

## Key data structure & algorithm
- **Entry format:** `<mode> <name>\0` followed by 20 raw hash bytes. Entries are concatenated with no separator.
- **Sort order:** by the raw bytes of the name. A folder is compared as if its name ended in `/`. So the characters that matter are `-` (0x2d), `.` (0x2e), `/` (0x2f) and `0` (0x30). That explains the observed order above: `foo-bar` < `foo.txt` < `foo/` < `foo0`.
- **Cost:** reading all file bytes once, plus a sort of k entries per folder (k log k).
- **Invariant:** the same folder always gives the same bytes, so the same hash. The sort must be fixed, or one folder would get two names.

Diagram: two folders share one blob, because both contain the same content.

```
root tree  (hash R)
 ├─ docs/   -> tree D  (hash D)
 │            └─ notes.txt -> blob X
 └─ notes.txt -> blob X      <- same blob, stored once
```

Changing `docs/notes.txt` gives a new blob, then a new `D`, then a new `R`. Any other folder keeps its old hash.

## Gotchas
- **Mode:** Git stores a folder mode as `40000`, but prints it as `040000`. tgit writes `40000`, because fsck complains about a leading zero.
- **Raw hash bytes:** the 20 hash bytes can contain any byte, including a space or NUL. So parse by position. Never split the tree on those bytes.
- **Where write-tree reads from:** in M1, `write-tree` reads the working folder. In M2, it reads the index (ADR-010).
- **Leftover blobs:** a rejected `write-tree` can leave unused blobs behind. This is harmless. They are just unreferenced objects.

## Open questions
To fill in at the M1 grill.
