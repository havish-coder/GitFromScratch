# M5b contract: packfiles and deltas

**Status: written by member 1 on 2026-12-30.** All files it changes belong to member 1. The reasons are in ADR-020. Built in three pull requests: sections 2 to 4 (reading), sections 5 and 6 (writing), sections 7 and 8 (sending).

**In one sentence:** many objects lie in one file, some of them only as the difference to another, and nobody outside `objects.py`, `packfile.py` and `transfer.py` notices.

## 1. Words and rules

- A **pack** is `objects/pack/pack-<40 hex>.pack`: many objects, one after another. (Git also makes some called `loose-*`. Any name counts that doesn't start with a dot.) Its **index** has the same name with `.idx` and says where each object starts.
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
- **One listing isn't enough to say "not there".** While a `gc` works, a listing can miss the new pack and also the old one. So `look_again` lists the folder, opens the indexes, and lists it once more. The answer is used only if the second listing has no `.idx` or `.pack` that the first one hadn't. Otherwise it starts again, at most `LISTINGS` = 10 times, and then it raises a TgitError that says the pack folder keeps changing. Names that go away don't matter, and a pack that is gone when it is opened is left out: rule 3 says that its replacement was there before, so it is in the first listing or new in the second. So one `gc` costs one more round, however many packs it deletes. An index left behind without its pack costs nothing. (One gap is accepted: two whole `gc` runs, one after the other, within these two listings.)
- `objects/pack` missing or not a folder means no packs. A folder with such a name is not an index.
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
class Base: ...                            # Base(data): prepared for being compared with. It has `data`
def make(base, new, limit): ...            # a delta that turns base.data into new, with less than `limit` bytes, or None

# packfile.py, new in Pack
def entries(self): ...                     # [(oid, start, end, crc)] by position, from the index alone

# packing.py (new). It may import objects; packfile.py may not.
def stream(repo, objects): ...             # iterator of bytes: a whole pack. objects: [(oid, hint)], each oid once
def check(file): ...                       # (entries, checksum) of an open pack, after computing every object
def index(entries, checksum): ...          # the bytes of the .idx, equal to those of `git index-pack`
def keep(repo, temp, entries, checksum, hold=False): ...  # puts a checked pack and its index in their places;
                                           # the pack's path. hold: with a .keep, which the caller deletes
def gc(repo): ...                          # section 6
Entry = namedtuple("Entry", "oid kind size start end crc depth base")
#   by position. kind: a text, of a delta that of its result. size: as the header says, so of a delta its
#   instructions. base: the oid, or None. depth: 0 if stored whole. A checksum is 20 bytes, a hint bytes (b"": none)
```

**`make`** is deterministic, and its time grows with the size of `new`, not with base times new, also for hostile bytes (all zeros, one short pattern again and again).

**Which object becomes a delta of which (`stream`)**
- **As it is:** if a pack of ours has the object, its entry is used as it is, the compressed bytes copied after comparing their CRC. A delta gets a new header, since the distance has changed. This holds for a delta only if its base is among `objects`, base and result have at most `MAX_DELTA` = 4 MiB, and its depth stays at most `MAX_DEPTH` = 50. Otherwise it is rebuilt, and stored whole or as a new delta.
  If several packs have it, the one with the smallest name counts. So a chain only ever leads to the same pack or one before it, and packs that would lead in a circle together can't.
- **New deltas:** objects are sorted by kind, then by hint (the last part of the path), then those from packs first, the smallest first, then the loose ones, the largest first. Each that isn't a delta already is compared with at most `WINDOW` objects of the same kind before it, and becomes a delta of the one that gives the shortest instructions, if they have at most half as many bytes as the object. So the next version of a file is compared with its newest packed versions.
- **Not compared:** objects over `MAX_DELTA`; one that a used-again delta builds on (its chain would grow under it); two that lie in the same pack (that was tried when the pack was made).
- The window holds at most `WINDOW_BYTES` = 4 MiB of content (prepared for comparing, it takes about ten times that). Each comparison costs the sizes of both objects. Once these add up to `BUDGET`, nothing more is compared in this pack.
- A base always comes before what builds on it. Git often makes the smaller object a delta of the larger, so with the order above a base can come late: then it is written first, with the chain it needs. Equal ones are ordered by their hash. The same objects, stored the same way, always give the same bytes.
- `stream` never holds all contents in memory: at most the window, one object, and the chain it is rebuilding.

**`check`** trusts nothing but the bytes: signature, version, count, every header, that each zlib stream gives exactly the announced size, that nothing lies between the entries, every base in the pack, no circle, the checksum at the end and nothing after it. It computes each object once: those stored whole, then what builds on them, without recursion, and lets a base go after its last delta. Any fault is a BadPack that says where. It works for every pack Git makes, whatever its depth. (Limits for packs from the network come with section 7.)

**`keep`** writes the index beside the pack as `tmp_idx_*`, forces both to disk, renames the pack to `pack-<40 random hex digits>.pack`, then the index. If it is stopped before the index is in place, the pack goes again; after that it stays.

**No pack ever gets a name that was used before.** Git names a pack after its checksum, and accepts any other name too. With Git's names two `gc` at once could lose everything: A is about to delete the old pack P, B writes the same bytes again, so also as P, and is about to delete A's new pack. With fresh names, whoever deletes a file has put a newer pack with the same objects in place before, so the newest one always stays.

## 6. Commands

**`tgit gc`**
1. List the loose objects (`objects/??/<38 hex>`) and the packs. Packs with a `.keep` file, or a `.promisor` file (partial clones of Git), are left alone: they stay, and what lies only in them isn't listed. An object that is also loose or in another pack is listed and goes into the new pack too. If there is no loose object and at most one pack (those left alone don't count), there is nothing to pack: only old temporary files are deleted, as below.
2. Read all trees to find each object's hint: the smallest of the names it has in them.
3. Write all objects into one pack, `tmp_pack_*` in `objects/pack`. A damaged object ends it here, and nothing was changed.
4. `check` that file, and compare its names with those of step 1. Then `keep` with `hold`: the new pack gets a `.keep` before it appears, and that is deleted only after step 7. As long as it is there, no `gc`, ours or Git's, takes the pack away.
5. Look at the pack folder again: the new pack must be there with every name of step 1. (An antivirus may have taken it.) Otherwise it ends here with an error, and nothing is deleted.
6. Delete the loose files and packs of step 1. Before each one, look whether the new pack is still there, and stop with an error if not. A pack that has got a `.keep` meanwhile stays. Before the first pack and again after the last, Git's `multi-pack-index*` files are deleted, since they name packs that go now; Git can make them again. (One written in between would let Git delete our pack as unused.) Of a pack first the `.pack`, then `.idx`, `.rev`, `.bitmap` and `.mtimes`. Git's files are read-only, so that is taken off first. What Windows doesn't let go, for example because somebody is reading it, stays for the next time, a pack then with its index. That is no error, and `gc` doesn't wait for each file.
7. An `.idx` or `.rev` without its pack (left by a killed `gc`) is deleted only now, and only if every name in that index is in the new pack. Otherwise another `gc` could be putting that very pack in place. A `.rev` without its `.idx` stays. It does no harm. A `.pack` without its `.idx` is never deleted: if something took the index of a good pack, `git index-pack` can still make it again. (So a `gc` killed between the two renames of `keep` leaves one behind, which `count-objects` counts as garbage.)

- `tmp_pack_*` and `tmp_idx_*` older than a day are deleted, and so is a `.keep` with the text `held by tgit gc`, which a killed `gc` has left. Its own are deleted whatever happens, unless it is killed.
- **Two at the same time** are safe without a lock, also if one is `git gc` or `git repack`: each deletes only what it listed at its start, after its own pack with all of that is in place; no name of ours is used twice; and the `.keep` holds our pack while we delete. Without it, Git could write the old pack again under its old name and delete ours, while we delete the old one. (Seen in a trial: everything was gone.) Two at once can leave two packs, which the next `gc` joins.
- **One gap is accepted:** two `git repack` and one `tgit gc`, all three at the same time. `git gc` can't get there, because it runs only once at a time. If one takes away a pack that the other is just copying from, the other ends with an error and has deleted nothing. Empty folders in `objects/` stay, because a commit may be about to write into one.
- It prints one line: `packed 90 objects: 741 KiB -> 34 KiB` (`1 object`), or `nothing to pack`. The sizes are those of the loose files and packs of step 1 and of the new pack, both counted as in `count-objects`.

**`tgit count-objects [-v]`** prints what Git prints on Windows: `90 objects, 741 kilobytes`, and with `-v` the lines `count`, `size`, `in-pack`, `packs`, `size-pack`, `prune-packable`, `garbage`, `size-garbage`. Sizes are the bytes of the files (`.pack` and `.idx`), in KiB, rounded down. Garbage is what Git counts: in `objects/<2 hex digits>/` everything that isn't named like an object, and in `objects/pack/` everything except `.pack`, `.idx`, `.rev`, `.keep`, `.mtimes`, `.bitmap` and `.promisor` of a pack that has both `.pack` and `.idx`, and `multi-pack-index`. Folders count too. Strays elsewhere in `objects/` don't. Git's warnings about it are left out.

**`tgit verify-pack [-v] <file>...`** takes a name with `.pack`, `.idx` or neither. It runs `check` and compares names, positions and CRCs with the index (not its bytes: Git may write the same positions in 64 bits). With `-v` it prints the objects by position, the chain lengths and `<path>: ok`, exactly as Git does. A bad one: the reason on stderr, with `-v` also `<path>: bad` (after the list, if the pack is good and only its index is wrong), and exit code 1 at the end, after the others.

**`python -m forge gc`** (part 3) does the same as `tgit gc` for each repo of the server, one after another, also while the server runs.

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
- `test_packing.py`: section 5: `make` with thousands of random pairs, each applied again; `git verify-pack` accepts our packs, and our index equals Git's byte for byte; packs of Git used again; damage at every position of a small pack.
- `test_gc.py`: section 6: `git fsck` and `git cat-file` before and after; killed after each step; two at once; one while others read and write; the new pack taken away before step 5; the output of the two commands against Git's.
- `test_transfer.py`: section 7 and 8, with every limit.

## 10. Left out of M5b

Going on with a second copy when one is damaged: a broken index or a damaged object in a pack is an error that names the file, even if a good loose copy exists. Speed with very long chains, which only Git makes: 12,000 objects in chains of 4,000 take `gc` more than a minute. An automatic `gc`, deleting unreachable objects, `.midx`, `.rev`, bitmaps, Git's own protocol (so real `git clone` can't talk to our server).
