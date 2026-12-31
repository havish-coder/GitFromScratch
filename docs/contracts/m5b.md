# M5b contract: packfiles and deltas

**Status: written by member 1 on 2026-12-30.** All files it changes belong to member 1. The reasons are in ADR-020. Built in three pull requests: sections 2 to 4 (reading), sections 5 and 6 (writing), sections 7 and 8 (sending).

**In one sentence:** many objects lie in one file, some of them only as the difference to another, and nobody outside `objects.py`, `packfile.py` and `transfer.py` notices.

## 1. Words and rules

- A **pack** is `objects/pack/pack-<40 hex>.pack`: many objects, one after another. Its **index** has the same name with `.idx` and says where each object starts.
- A **loose** object is a file of its own, as before.
- A **delta** is an object stored as instructions: copy these bytes of the **base**, insert these new ones. A base may be a delta itself, which makes a **chain**. An object's **depth** is the number of deltas in its chain, 0 if it is stored whole.

**What must always hold**
1. An object's hash, kind and content don't depend on how it is stored.
2. No object is ever lost. `gc` moves objects into a pack and throws none away, not even unreachable ones.
3. A file is deleted only after the pack that replaces it was forced to disk and read back completely.
4. An index appears after its pack, by rename. A pack without an index doesn't count, and neither does an index without its pack.
5. Every object that is read is checked against its hash, wherever it comes from.
6. A pack from the network that breaks any rule stores nothing. (A good push that is refused at the branch, "fetch first", leaves its objects behind, as in M5.)

The formats are Git's: `gitformat-pack`, pack version 2 (3 is read too) and index version 2. Index version 1, `.midx`, `.rev` and bitmaps are not used. An index of version 1 is an error that names the file.

## 2. Deltas (`src/tgit/delta.py`)

Knows only bytes: no repo, no files.

```python
class BadDelta(TgitError): ...
def sizes(delta): ...              # (size of the base, size of the result, where the instructions begin)
def apply(base, delta): ...        # the result, or BadDelta
```

- `sizes` works with the first 20 bytes of a delta. A number that needs more than 10 bytes, or is cut, is BadDelta.
- `apply` refuses: a base of another size, a copy that reaches outside the base, an insert that is cut, the reserved instruction 0, and a result that is longer or shorter than announced. It stops as soon as the result would get too long, so it never makes more than the delta announces. That can still be much for a few bytes (150 bytes can announce 268 MiB), so whoever takes a delta from the network checks `sizes` first (section 7).
- A copy of size 0 means 65,536 bytes.

## 3. Reading packs (`src/tgit/packfile.py`)

Imports `delta` and `repo`, never `objects` or `transfer`.

```python
class BadPack(TgitError): ...              # the message always names the file

class Pack:                                # one index, and where its pack is. It never changes.
    path                                   # of the .pack
    count
    def find(self, oid): ...               # where the object starts, or None
    def oids(self): ...                    # all names, sorted
    def starting_with(self, prefix): ...   # names that begin with these hex digits (0 to 40), sorted
    def read(self, oid): ...               # (kind, content). BadPack; Vanished if the file is gone
    def size(self, oid): ...               # (kind, size of the content), unpacking only a few bytes

class Vanished(Exception): ...             # a `gc` has deleted this pack. Never leaves objects.py

def known(repo): ...                       # tuple of Packs, from memory if this folder was read before
def look_again(repo): ...                  # the same, after reading the folder now
```

- **Opening an index** checks its signature, version, size, the 256 counters (never falling), its own checksum, and that the pack has the same number of objects and the same checksum in its last 20 bytes. The checksum of the whole pack is **not** computed here: that costs as much as reading all of it.
- An index whose pack is missing is left out, silently: a `gc` was just deleting them. A broken one is a BadPack.
- `look_again` keeps the Packs it already has, if name, size and time of the index are the same.
- **One listing isn't enough to say "not there".** While a `gc` works, a listing can miss the new pack and also the old one. So `look_again` lists the folder, opens the indexes, and lists it once more. The answer is used only if the second listing has no `pack-*.idx` or `pack-*.pack` that the first one hadn't. Otherwise it starts again, at most `LISTINGS` = 10 times, and then it raises a TgitError that says the pack folder keeps changing. Names that go away don't matter, and a pack that is gone when it is opened is left out: rule 3 says that its replacement was there before, so it is in the first listing or new in the second. So one `gc` costs one more round, however many packs it deletes. An index left behind without its pack costs nothing. (One gap is accepted: two whole `gc` runs, one after the other, within these two listings.)
- `objects/pack` missing or not a folder means no packs. A folder called `pack-*.idx` is not an index.
- **Reading** follows the chain down to an object that is stored whole and then applies the deltas upwards, without recursion. Both kinds of base work: at a distance (`OFS_DELTA`) and by hash (`REF_DELTA`), which must be in the same pack. A chain that meets itself is a BadPack. There is no limit for the length of a chain.
- Unpacking never makes more than the size in the entry's header, plus one byte to notice that there is more.
- Kinds: commit, tree, blob, tag. The kind of a delta is that of the end of its chain.
- 64-bit positions (packs over 2 GB) work.
- Files are open only during one `read` or `size`, because Windows can't delete an open file.
- **Memory:** recently rebuilt objects of chains are kept, at most `CACHE` = 32 MiB of content together and none over 4 MiB, the longest unused goes first. The indexes of at most 64 repos are kept. Both are safe for several threads.

`Pack` doesn't compare the hash of what it read. `objects.read_object` does that, for all.

## 4. Changes in other files for reading

**`objects.py`**

```python
def has(repo, oid): ...                    # whether it is stored, without reading it
def size(repo, oid): ...                   # (kind, size), unpacking only the beginning
def starting_with(repo, prefix): ...       # all stored names with this beginning (2 digits or more), sorted
```

- **Where an object is looked for:** in the known packs, then as a loose file, then in the packs after looking at the folder again. With this order a `gc` that runs at the same time can't make an object invisible: its pack is there before the loose file goes. If a pack vanishes under the last look, it looks again, at most 5 times.
- `read_object` gives `(kind, content)` as before and checks the hash. For a damaged object in a pack the message names the pack.
- `write_object` stores nothing if `has` says yes. So `has` doesn't trust an index in memory alone: the pack must still be there.
- An `oid` that isn't 40 hex digits is refused by all of them, as before.

| File | Change |
|---|---|
| `refs.py` | `_objects_starting` becomes `objects.starting_with` |
| `web_read.py` | `reaches` uses `objects.has`, `blob_size` uses `objects.size` |
| `transfer.py` | `receive` uses `objects.has`. `pack` sends a loose object as it is and compresses a packed one anew, until section 7 replaces it |

## 5. Writing packs

```python
# delta.py
class Base: ...                            # Base(data): prepared for being compared with
def make(base, new, limit): ...            # the shortest delta it finds with less than `limit` bytes, or None

# packfile.py
def stream(repo, objects): ...             # iterator of bytes: a pack. objects: [(oid, hint)]
def check(file, ...): ...                  # rebuilds and hashes every object of a pack once
def index(entries, checksum): ...          # the bytes of the .idx, equal to those of `git index-pack`
def keep(repo, file, entries): ...         # puts pack and index in their places
```

- **Finding a base:** objects are sorted by kind, then by the last part of their path (`hint`), then the largest first. Each is compared with a few before it. None over `MAX_DELTA` = 4 MiB is compared, and a budget of compared bytes for the whole pack ends the search. After that, objects are stored whole.
- **At most `MAX_DEPTH` = 50** deltas in a chain.
- **Using a delta again:** if an object is a delta in one of our packs and its base goes into the new pack too, the compressed instructions are copied after comparing their CRC, with a new header, since the distance has changed. Deeper than 50, or in a circle over several packs: stored whole.
- A base always comes before what builds on it. The result depends only on the objects and how they are stored, so the same `gc` twice gives the same pack.
- `stream` holds only a few objects in memory.
- **`check`** computes every object once: first those stored whole, then what builds on them. It gives kind, hash, CRC and position of each.

## 6. Commands

**`tgit gc`**
1. List the loose objects and the packs. Packs with a `.keep` file are left alone. If there is no loose object and at most one pack, there is nothing to do.
2. Write all of them into one pack, `tmp_pack_*` in `objects/pack`. A damaged object ends it here, and nothing was changed.
3. Force it to disk, `check` it, and compare the list of names with that of step 1.
4. Write the index, rename the pack, rename the index.
5. Delete the loose files and packs of step 1, except the new pack itself; of a pack first the `.pack`, then `.idx` and `.rev`. What Windows doesn't let go stays for the next time.
6. An `.idx` or `.rev` whose pack is missing (a `gc` was killed in step 5) is deleted, also when there is nothing else to do.

Two at the same time are safe without a lock: each deletes only what it listed at its start, after its own pack with all of that is in place. Empty folders in `objects/` stay, because a commit may be about to write into one.

**`tgit count-objects [-v]`** and **`tgit verify-pack [-v] <file>...`** print what Git prints.

**`python -m forge gc`** does the same for each repo of the server, one after another, also while the server runs.

## 7. Sending (`src/tgit/transfer.py`)

The routes, the wants and haves and all refusals stay as in `m5.md`. Only the stream changes: it is a pack. A stream that begins with `TGITOBJ1` is refused with `this tgit is too old for the server: update it`.

- `missing` also gives each object's hint.
- **`receive`:** `check` with the limits of M5, which count unpacked bytes, deltas and their results alike. Also refused from the network: a chain deeper than 50, a delta whose base or result is over 4 MiB (by `delta.sizes`, before `apply`), an object twice, a tag. Then every tree is checked as before, and every link must lead to an object of the right kind in the pack, or to one whose whole history is stored. The order inside the pack doesn't matter.
- **Fewer than `KEEP` = 100 objects** are stored loose, and otherwise the pack is kept with an index of our own.

## 8. Thin packs

- The sender may use objects as bases that the receiver has for certain: those the `have` commits reach. They are named by hash (`REF_DELTA`) and aren't in the pack.
- The receiver takes such a base only from its own store. A pack that is kept gets its missing bases added at the end, with a new count and checksum, because rule 4 of `gitformat-pack` wants it complete.

## 9. Tests

Real Git is the judge. Its side runs with the fixture `git`, always in `tmp_path`.

- `test_delta.py`: every rule of section 2; random deltas against a slow and simple second implementation; a changed byte at every position ends in BadDelta or in another result, never in another exception.
- `test_packfile.py`: packs that Git made with different settings (`--depth`, `--window`, `repack.usedeltabaseoffset=false`, 64-bit positions with `git index-pack --index-version=2,0x40`), read object by object; damage at every position of a small pack and index; a circle of `REF_DELTA`; memory; threads.
- `test_packed_objects.py`: section 4; the order of looking, with a `gc` in between; the commands (`log`, `status`, `diff`, `switch`, `merge`, `cat-file`, short hashes) and the web pages on a repo that Git has packed.
- `test_gc.py`: sections 5 and 6: `git verify-pack` and `git fsck` accept our packs; our index equals Git's byte for byte; killed after each step; two at once; one while others read and write.
- `test_transfer.py`: section 7 and 8, with every limit.

## 10. Left out of M5b

Going on with a second copy when one is damaged: a broken index or a damaged object in a pack is an error that names the file, even if a good loose copy exists. An automatic `gc`, deleting unreachable objects, `.midx`, `.rev`, bitmaps, Git's own protocol (so real `git clone` can't talk to our server).
