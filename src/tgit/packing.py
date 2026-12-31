"""Writing packs: which object is stored how, checking a pack, `gc` and its two helpers.

`gc` deletes files, so one rule carries everything: a file goes only when the pack that
holds its objects was forced to disk, read back object by object, and is in its place.
"""

import hashlib
import os
import re
import secrets
import stat
import struct
import tempfile
import time
import zlib
from collections import Counter, deque, namedtuple
from contextlib import suppress
from pathlib import Path

from tgit import delta, objects, packfile
from tgit.packfile import HEAD, KINDS, OFS_DELTA, REF_DELTA, BadPack, Pack
from tgit.repo import TgitError, read_file, retried

MAX_DELTA = 4 << 20  # bigger objects are never a delta nor the base of one that is made
MAX_DEPTH = 50  # deltas in a chain: reading an object costs its whole chain
WINDOW = 10  # objects before this one that it is compared with
WINDOW_BYTES = 4 << 20  # of content they hold together; prepared it takes ten times that
BUDGET = 500 << 20  # bytes of objects compared in one pack, then no more searching
TEMP_AGE = 24 * 3600  # seconds after which a temporary file is nobody's any more
HOLD = b"held by tgit gc\n"  # in the .keep of a pack that a gc is just putting in place
NUMBERS = {kind: number for number, kind in KINDS.items()}

Entry = namedtuple("Entry", "oid kind size start end crc depth base")
_Stored = namedtuple("_Stored", "pack start end crc")  # where an object lies in our packs


# --- writing a pack --------------------------------------------------------------


def stream(repo, objects_):
    """The bytes of a pack of the (oid, hint) pairs, piece by piece.

    First it is settled which entries of our packs are used again, so that no chain can
    grow afterwards; then the objects are written in their sorted order, each new delta on
    one that is written already. The same objects, stored the same way, give the same bytes.
    """
    hints = dict(objects_)
    stored, starts = {}, {}
    for pack in packfile.look_again(repo):  # by name, so the smallest name counts
        for oid, start, end, crc in pack.entries():
            starts.setdefault(pack, {})[start] = oid
            if oid in hints:
                stored.setdefault(oid, _Stored(pack, start, end, crc))
    kinds, sizes = {}, {}
    for oid in hints:
        kinds[oid], sizes[oid] = objects.size(repo, oid)

    def place(oid):
        """Similar things together: the next version of a file meets its newest packed ones."""
        size = sizes[oid] if oid in stored else -sizes[oid]
        return NUMBERS[kinds[oid]], hints[oid], oid not in stored, size, oid

    order = sorted(hints, key=place)
    bases = _used_again(stored, starts, sizes)  # oid -> the base of its delta
    depths = _depths(order, bases)  # may take some out of `bases`
    built_on = set(bases.values())

    head = struct.pack(">4sII", b"PACK", 2, len(order))
    total, position, written = hashlib.sha1(head), len(head), {}
    yield head
    window, kind, spent = deque(), None, 0
    for oid in order:
        if kinds[oid] != kind:
            window.clear()
            kind = kinds[oid]
        this = _Candidate(oid, stored.get(oid), sizes[oid])
        made = None
        if oid not in bases and oid not in built_on and this.size <= MAX_DELTA:
            made, spent = _best(repo, this, window, depths, spent)
            if made:
                bases[oid], depths[oid] = made[0], depths[made[0]] + 1

        chain = [] if oid in written else [oid]
        while chain and (base := bases.get(chain[-1])) and base not in written:
            chain.append(base)  # it comes first
        for name in reversed(chain):
            distance = position - written[bases[name]] if name in bases else None
            if made and name == oid:
                entry = _entry(OFS_DELTA, len(made[1]), distance) + zlib.compress(made[1])
            else:
                entry = _copied(stored.get(name), name, distance)
            if entry is None:
                its_kind, data = (
                    (kinds[name], this.data)
                    if name == oid and this.data is not None
                    else objects.read_object(repo, name)
                )
                entry = _entry(NUMBERS[its_kind], len(data)) + zlib.compress(data)
            written[name] = position
            position += len(entry)
            total.update(entry)
            yield entry

        if this.size <= MAX_DELTA:
            window.append(this)
        while window and (
            len(window) > WINDOW or sum(other.size for other in window) > WINDOW_BYTES
        ):
            window.popleft()
    yield total.digest()


def _used_again(stored, starts, sizes):
    """{oid: base} for the deltas of our packs whose base is asked for too and isn't, like
    the result, over MAX_DELTA."""
    found, by_pack = {}, {}
    for oid, where in stored.items():
        by_pack.setdefault(where.pack, []).append(oid)
    for pack, names in by_pack.items():
        with open(pack.path, "rb") as file:
            for oid in names:
                file.seek(stored[oid].start)
                kind, _, base, _ = _header(file.read(HEAD), stored[oid].start, pack, oid)
                if kind == OFS_DELTA:
                    base = starts[pack].get(base)
                elif kind == REF_DELTA:
                    base = base.hex()
                if base in sizes and max(sizes[base], sizes[oid]) <= MAX_DELTA:
                    found[oid] = base
    return found


def _depths(order, bases):
    """{oid: deltas in its chain}. Where a chain would get longer than MAX_DEPTH it is cut:
    that one is taken out of `bases` and built again. Each object is walked over once."""
    depths = {}
    for first in order:
        path = {}  # an ordered set
        oid = first
        while oid is not None and oid not in depths:
            if oid in path:  # only in a damaged pack
                raise BadPack(f"the chain of object {oid} meets itself")
            path[oid] = None
            oid = bases.get(oid)
        for oid in reversed(path):
            depth = depths[bases[oid]] + 1 if oid in bases else 0
            if depth > MAX_DEPTH:
                del bases[oid]
                depth = 0
            depths[oid] = depth
    return depths


class _Candidate:
    """An object in the window. Its content is read, and prepared, only if it is compared."""

    def __init__(self, oid, stored, size):
        self.oid, self.size = oid, size
        self.pack = stored.pack if stored else None
        self.data = self.base = None

    def content(self, repo):
        if self.data is None:
            self.data = objects.read_object(repo, self.oid)[1]
        return self.data


def _best(repo, this, window, depths, spent):
    """((base, delta), spent) for the shortest delta of at most half the object's size that
    the window gives, or (None, spent). A comparison costs both sizes against BUDGET."""
    best, limit = None, this.size // 2 + 1
    for other in reversed(window):  # the nearest first, which wins among equals
        if spent >= BUDGET:
            break
        if depths[other.oid] >= MAX_DEPTH or (this.pack and this.pack is other.pack):
            continue  # in the same pack: that was tried when the pack was made
        if other.base is None:
            other.base = delta.Base(other.content(repo))
        made = delta.make(other.base, this.content(repo), limit)
        spent += this.size + other.size
        if made is not None:
            best, limit = (other.oid, made), len(made)
    return best, spent


def _header(head, start, pack, oid):
    try:
        return packfile.entry_header(head, start)
    except (BadPack, IndexError) as e:
        raise BadPack(f"{pack.path}: object {oid}: {e}") from e


def _copied(where, oid, distance):
    """The stored entry of `oid` as it is, its compressed bytes checked against the CRC; a
    delta gets a new header. None if there is none that can be used: distance says whether
    a delta is wanted."""
    if where is None:
        return None
    with open(where.pack.path, "rb") as file:
        file.seek(where.start)
        data = file.read(where.end - where.start)
    if zlib.crc32(data) != where.crc:
        raise BadPack(f"{where.pack.path}: object {oid}: wrong CRC")
    kind, size, _, used = _header(data, where.start, where.pack, oid)
    if (kind in (OFS_DELTA, REF_DELTA)) != (distance is not None):
        return None
    return data if distance is None else _entry(OFS_DELTA, size, distance) + data[used:]


def _entry(kind, size, distance=None):
    """The header of an entry: type and size, and for a delta how far back its base is."""
    byte, size, out = kind << 4 | size & 15, size >> 4, bytearray()
    while size:
        out.append(byte | 128)
        byte, size = size & 127, size >> 7
    out.append(byte)
    if distance is not None:
        back = [distance & 127]
        while distance := distance >> 7:
            distance -= 1
            back.append(128 | distance & 127)
        out += bytes(reversed(back))
    return bytes(out)


# --- reading a pack back ---------------------------------------------------------


def check(file):
    """(entries by position, checksum) of the pack in the open `file`, after computing
    every object in it. Trusts nothing but the bytes: BadPack says what is wrong where."""
    at = 0
    try:
        end = file.seek(0, 2) - 20
        file.seek(0)
        head = file.read(12)
        if end < 12 or head[:4] != b"PACK" or head[4:8] not in (b"\0\0\0\2", b"\0\0\0\3"):
            raise BadPack("not a pack of version 2 or 3")
        file.seek(0)
        total = hashlib.sha1()
        for left in range(end, 0, -(1 << 20)):
            total.update(file.read(min(left, 1 << 20)))
        checksum = total.digest()
        if file.read(20) != checksum:
            raise BadPack("wrong checksum")

        raw, found = {}, {}  # by position: what the entry says, and what it gives
        at = 12
        for _ in range(int.from_bytes(head[8:], "big")):
            if at >= end:
                raise BadPack("fewer objects than announced")
            file.seek(at)
            kind, size, base, used = packfile.entry_header(file.read(HEAD), at)
            data, after = packfile.inflate(file, at + used, size)
            if after > end:
                raise BadPack("the last object reaches into the checksum")
            file.seek(at)
            raw[at] = kind, size, base, at + used, after, zlib.crc32(file.read(after - at))
            if base is None:
                found[at] = objects.hash_object(KINDS[kind], data), KINDS[kind], 0, None
            at = after
        if at != end:
            raise BadPack("more bytes than the announced objects")
        _resolve(file, raw, found)
    except (BadPack, delta.BadDelta, zlib.error, IndexError) as e:
        raise BadPack(f"{file.name}: at {at}: {e}") from e
    entries = []
    for start, (_, size, _, _, after, crc) in raw.items():
        oid, kind, depth, base = found[start]
        entries.append(Entry(oid, kind, size, start, after, crc, depth, base))
    return entries, checksum


def _resolve(file, raw, found):
    """Fill `found` for the deltas: from each whole object to all that builds on it, with a
    stack instead of recursion. A base is let go when its last delta is made."""
    waiting = {}  # position or 20-byte name of a base -> positions of the deltas on it
    for at, (_, _, base, *_) in raw.items():
        if base is not None:
            if isinstance(base, int) and base not in raw:
                raise BadPack(f"the base of the entry at {at} is not where an entry starts")
            waiting.setdefault(base, []).append(at)

    def on(at):
        return waiting.pop(at, []) + waiting.pop(bytes.fromhex(found[at][0]), [])

    def data_of(at):
        _, size, _, data_at, _, _ = raw[at]
        return packfile.inflate(file, data_at, size)[0]

    for root in list(found):
        kids = on(root)
        stack = [(root, data_of(root), kids)] if kids else []
        while stack:
            base_at, data, kids = stack[-1]
            at = kids.pop()
            if not kids:
                stack.pop()
            oid, kind, depth, _ = found[base_at]
            data = delta.apply(data, data_of(at))
            found[at] = objects.hash_object(kind, data), kind, depth + 1, oid
            if more := on(at):
                stack.append((at, data, more))
    if len(found) != len(raw):
        raise BadPack("a delta has no base in the pack, or bases go in a circle")


def index(entries, checksum):
    """The .idx of a pack with these entries, as `git index-pack` writes it."""
    rows = sorted((entry.oid, entry.start, entry.crc) for entry in entries)
    firsts = Counter(int(oid[:2], 16) for oid, _, _ in rows)
    out = bytearray(b"\xfftOc\0\0\0\2")
    count = 0
    for byte in range(256):
        count += firsts[byte]
        out += struct.pack(">I", count)
    out += b"".join(bytes.fromhex(oid) for oid, _, _ in rows)
    out += b"".join(struct.pack(">I", crc) for _, _, crc in rows)
    wide = bytearray()
    for _, start, _ in rows:
        if start > 0x7FFFFFFF:  # the top bit says: in the table of 8-byte positions
            out += struct.pack(">I", 0x80000000 | len(wide) // 8)
            wide += struct.pack(">Q", start)
        else:
            out += struct.pack(">I", start)
    out += wide + checksum
    return bytes(out + hashlib.sha1(out).digest())


def keep(repo, temp, entries, checksum, hold=False):
    """Put the checked pack `temp` and its index in their places; the pack's path. Both are
    on disk before the first rename, and the index comes last: without it there is no pack.

    The name is one that no pack ever had, not the checksum as in Git: a gc that is about to
    delete a pack of the same bytes would delete this one instead.

    With `hold` a .keep is there before the pack: then no gc, ours or Git's, takes it away
    until the caller deletes that file.
    """
    folder = Path(repo, "objects", "pack")
    target = folder / f"pack-{secrets.token_hex(20)}.pack"
    handle, idx = tempfile.mkstemp(prefix="tmp_idx_", dir=folder)
    try:
        if hold:
            target.with_suffix(".keep").write_bytes(HOLD)
        with os.fdopen(handle, "wb") as file:
            file.write(index(entries, checksum))
            file.flush()
            os.fsync(file.fileno())
        with open(temp, "rb+") as file:  # Windows forces only a file it may write
            os.fsync(file.fileno())
        for source, place in (temp, target), (idx, target.with_suffix(".idx")):
            retried(lambda: os.replace(source, place), source)  # an antivirus may hold it
    except BaseException:
        # Without its index it is of no use, and only we know its name. With it, it stays:
        # another gc may have seen it already and deleted what it holds.
        if not target.with_suffix(".idx").exists():
            _remove(target)
        _remove(target.with_suffix(".keep"))
        raise
    finally:
        _remove(idx)
    return target


def _remove(path):
    """Delete if Windows lets us, at once or not at all. True if the file is gone."""
    with suppress(OSError):
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


# --- gc --------------------------------------------------------------------------


def gc(repo):
    """Put all loose objects and packs into one pack; the line to print. No object is thrown
    away, and nothing is deleted before step 6.

    From the moment the new pack appears until the last delete, its .keep holds it. Without
    that, a `git repack` at the same moment could write the old pack again, under its old
    name, and delete ours, while we delete the old one: nothing would be left.
    """
    repo = Path(os.path.abspath(repo))  # as the Packs name theirs
    folder = repo / "objects" / "pack"
    _clean(folder)

    # 1. What there is now. Only this is ever deleted.
    loose = _loose(repo)
    old = [pack for pack in packfile.look_again(repo) if not _is_kept(pack.path)]
    if not loose and len(old) <= 1:
        return "nothing to pack"
    names = set(loose).union(*(pack.oids() for pack in old))
    files = [*loose.values()]
    files += [path for pack in old for path in (pack.path, pack.path.with_suffix(".idx"))]
    size_before = _total(files)

    # 2 to 4. One pack of all of it, read back completely, then put in its place.
    folder.mkdir(exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix="tmp_pack_", dir=folder)
    try:
        with os.fdopen(handle, "wb") as file:
            hints = _hints(repo, names)
            for piece in stream(repo, [(oid, hints.get(oid, b"")) for oid in sorted(names)]):
                file.write(piece)
        with open(temp, "rb") as file:
            entries, checksum = check(file)
        if len(entries) != len(names) or {entry.oid for entry in entries} != names:
            raise TgitError("the new pack has not the objects it should: nothing was deleted")
        new = keep(repo, temp, entries, checksum, hold=True)
    except FileNotFoundError as e:
        raise TgitError(f"{e.filename} is gone, is another gc running? Nothing was deleted") from e
    finally:
        _remove(temp)  # gone already if it was renamed

    try:
        # 5. Is it really there, with everything? An antivirus may have taken it.
        there = {oid for pack in packfile.look_again(repo) if pack.path == new
                 for oid in pack.oids()}
        if not names <= there:
            raise TgitError(f"{new} is not there with all objects: nothing was deleted")
        size_after = _total([new, new.with_suffix(".idx")])
        _delete_old(folder, new, loose, old)
        _delete_orphans(folder, names)
    finally:
        _remove(new.with_suffix(".keep"))
    count = f"{len(names)} object{'' if len(names) == 1 else 's'}"
    return f"packed {count}: {size_before // 1024} KiB -> {size_after // 1024} KiB"


def _is_kept(path):
    """Whether this pack must stay as it is: somebody said so, or a partial clone of Git's
    needs to know which objects came with it."""
    return path.with_suffix(".keep").exists() or path.with_suffix(".promisor").exists()


def _clean(folder):
    """Delete what a killed gc left: old temporary files, and the .keep of its pack."""
    for path in (*folder.glob("tmp_pack_*"), *folder.glob("tmp_idx_*"), *folder.glob("*.keep")):
        with suppress(OSError):
            if time.time() - path.stat().st_mtime > TEMP_AGE:
                if path.suffix != ".keep" or path.read_bytes() == HOLD:
                    _remove(path)


def _delete_old(folder, new, loose, old):
    """6. Delete what the new pack replaces. What Windows holds stays for the next time.
    Before each file a look whether the new pack is still there."""

    def remove(path):
        if not (new.exists() and new.with_suffix(".idx").exists()):
            raise TgitError(f"{new} was taken away while gc deleted what it replaces: "
                            "bring it back, for example from your antivirus")
        return _remove(path)

    for path in loose.values():
        remove(path)
    if old:
        _delete_joint_index(folder)
    for pack in old:
        # The .pack first: then the rest counts no more.
        if not _is_kept(pack.path) and remove(pack.path):
            for suffix in (".idx", ".rev", ".bitmap", ".mtimes"):
                _remove(pack.path.with_suffix(suffix))
    if old:  # Git may have made a new one meanwhile, and would trust it once ours is free
        _delete_joint_index(folder)


def _delete_joint_index(folder):
    """Delete Git's index over several packs: it names packs that go. Only a help for speed."""
    for path in folder.glob("multi-pack-index*"):
        if path.is_dir():
            for inner in path.iterdir():
                _remove(inner)
            with suppress(OSError):
                path.rmdir()
        else:
            _remove(path)


def _delete_orphans(folder, names):
    """7. Delete an index without its pack, left by a killed gc. If it names anything that
    isn't in our pack, somebody may be just putting its pack in place."""
    for idx in folder.glob("*.idx"):
        if idx.name.startswith(".") or idx.with_suffix(".pack").exists():
            continue
        try:
            named = set(Pack(idx, None, alone=True).oids())
        except (TgitError, OSError):
            continue
        if named <= names:
            _remove(idx.with_suffix(".rev"))
            _remove(idx)


def _loose(repo):
    """{oid: path} of the loose objects."""
    found = {}
    for path in Path(repo).absolute().glob("objects/??/*"):
        oid = path.parent.name + path.name
        if re.fullmatch("[0-9a-f]{40}", oid) and path.is_file():
            found[oid] = path
    return found


def _total(paths):
    total = 0
    for path in paths:
        with suppress(FileNotFoundError):  # another gc was here
            total += os.path.getsize(path)
    return total


def _hints(repo, names):
    """{oid: the smallest of the names it has in the trees among `names`}. Versions of a
    file have the same name, and that brings them next to each other."""
    hints = {}
    for oid in names:
        if objects.size(repo, oid)[0] == "tree":
            for _, name, child in objects.parse_tree(objects.read_object(repo, oid)[1]):
                hints[child] = min(name, hints.get(child, name))
    return hints


# --- count-objects and verify-pack -------------------------------------------------


def count_objects(repo):
    """What `git count-objects -v` counts, as a dict in its order; sizes in bytes."""
    top = Path(repo) / "objects"
    loose, garbage = [], []
    for folder in top.iterdir():
        if re.fullmatch("[0-9a-f]{2}", folder.name) and folder.is_dir():
            for path in folder.iterdir():
                real = re.fullmatch("[0-9a-f]{38}", path.name) and path.is_file()
                (loose if real else garbage).append(path)

    inside = list((top / "pack").iterdir()) if (top / "pack").is_dir() else []
    files = {path.name for path in inside if path.is_file()}
    whole = {name[:-4] for name in files if name.endswith(".idx")}
    whole = {stem for stem in whole if stem + ".pack" in files}
    belonging = (".pack", ".idx", ".rev", ".keep", ".mtimes", ".bitmap", ".promisor")
    for path in inside:
        of_a_pack = path.suffix in belonging and path.stem in whole
        if path.name != "multi-pack-index" and not of_a_pack:
            garbage.append(path)

    packs = []
    for stem in sorted(whole):
        with suppress(TgitError, OSError):
            packs.append(Pack(top / "pack" / f"{stem}.idx", None, alone=True))
    packed = {oid for pack in packs for oid in pack.oids()}
    return {
        "count": len(loose),
        "size": _total(loose),
        "in-pack": sum(pack.count for pack in packs),
        "packs": len(packs),
        "size-pack": _total(
            path for pack in packs for path in (pack.path, pack.path.with_suffix(".idx"))
        ),
        "prune-packable": sum(path.parent.name + path.name in packed for path in loose),
        "garbage": len(garbage),
        "size-garbage": _total(path for path in garbage if path.is_file()),
    }


def verify(name, verbose):
    """(text for stdout, what is wrong or None) for one pack, as `git verify-pack` says it.

    The pack is computed object by object, then the index must name the same objects at the
    same places with the same CRCs. An index that can't even be read stops before the list.
    """
    stem = name.removesuffix(".pack").removesuffix(".idx")
    path, lines, listed, wrong = stem + ".pack", [], None, None
    try:
        try:
            listed = Pack(Path(stem + ".idx"), None, alone=True).entries()
        except packfile.BadChecksum as e:
            wrong = e
        with open(path, "rb") as file:
            entries, checksum = check(file)
        if verbose:
            lines = _listed(entries)
        if wrong is None:
            says = [(oid, start, crc) for oid, start, _, crc in listed]
            is_so = [(entry.oid, entry.start, entry.crc) for entry in entries]
            of_pack = read_file(Path(stem + ".idx"))[-40:-20]
            if sorted(says) != sorted(is_so) or of_pack != checksum:
                wrong = BadPack(f"{stem}.idx: does not match {path}")
    except (TgitError, OSError) as e:
        wrong = e
    if verbose:
        lines.append(f"{path}: {'bad' if wrong else 'ok'}")
    return "".join(line + "\n" for line in lines), wrong


def _listed(entries):
    """The lines of `verify-pack -v` for the objects and the lengths of their chains."""
    lines = []
    for entry in entries:
        line = f"{entry.oid} {entry.kind:<6} {entry.size} {entry.end - entry.start} {entry.start}"
        lines.append(line + (f" {entry.depth} {entry.base}" if entry.base else ""))
    chains = Counter(entry.depth for entry in entries)
    for depth in sorted(chains):
        title = f"chain length = {depth}" if depth else "non delta"
        lines.append(f"{title}: {chains[depth]} object{'' if chains[depth] == 1 else 's'}")
    return lines
