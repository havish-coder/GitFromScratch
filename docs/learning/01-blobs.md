# 01 — Blobs

## My prediction
Not given: I asked to see it in real Git first.

## What we observed
Real Git, in a scratch repo:

- We stored `a.txt`, which has 1,000 lines. Git gave the name `ff32bca9041a6efd642eb077f25ac0e5f1ca32c7`. The repo had 1 object.
- We copied it to `b.txt`, unchanged. Git gave the same name. The repo still had 1 object. Identical content is stored once.
- We changed line 500 of `b.txt`. Git gave the name `9440136e9148575bb5f46dbe5b65b305d6d5d906`. The repo had 2 objects. The new one holds all 1,000 lines: 8,901 bytes, or 1,940 bytes on disk after compression.
- No file name is stored in a blob. Only the content is.
- The decompressed object starts with `blob 8901` followed by a NUL byte, then `line 1`.

## How it really works
A blob is the content of one file, and nothing else. Git (and tgit) is a key-value store:

- The key is the SHA-1 of the text `<type> <size>\0<content>`.
- The value is those same bytes, zlib-compressed, saved at `objects/ab/cdef...`. The first two hex digits make the folder name.

Each blob is a full snapshot, not a diff. Two versions of a long file are two full blobs. Git only stores deltas inside a packfile, which is M5b, not here.

## Key data structure & algorithm
- **Data structure:** a flat map from name to bytes. The name is the hash of the bytes.
- **Write** (`write_object` in `src/tgit/objects.py`): hash the header and content. If the file already exists, return the name. Otherwise write a temp file in the same folder, then rename it into place. Cost is linear in the size of the content.
- **Read** (`read_object`): find the path from the name, decompress, check the header, check the size, and check that the SHA-1 of the whole decompressed object equals the name. Cost is linear in the size too. One path lookup finds the object.
- **Invariant:** the name equals the hash of the content. So an object that exists is never rewritten. If the name is correct, the content is correct.

```
name = sha1("blob <size>\0<content>")
objects/
  ff/32bca9041a6efd642eb077f25ac0e5f1ca32c7   <- zlib("blob 8893\0line 1...")
  94/40136e9148575bb5f46dbe5b65b305d6d5d906   <- zlib("blob 8901\0line 1...", line 500 changed)
```

## Gotchas
- **Garbage bytes:** Git and tgit both reject an object that is not valid zlib.
- **Valid zlib, wrong content:** Git's `cat-file` prints the wrong content and exits with 0. Only `fsck` notices, with the message "hash-path mismatch". tgit rejects this on every read, because it re-hashes the object.
- **Windows line endings:** text-mode stdout turns `\n` into `\r\n`. So tgit writes raw bytes. Converting line endings before hashing changes the hash.

## Open questions
To fill in at the M1 grill.
