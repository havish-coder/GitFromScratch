"""Reading packs: many objects in one .pack file, and an .idx that says where each starts.

A `Pack` is one index held in memory. Nothing about it changes after it is opened, so threads
can share it. The .pack file is open only during one `read` or `size`, because Windows can't
delete an open file. Hashes of objects are not compared here: objects.read_object does that.
"""

import hashlib
import os
import struct
import sys
import threading
import zlib
from bisect import bisect_left
from collections import OrderedDict
from contextlib import contextmanager
from itertools import count
from pathlib import Path

from tgit import delta
from tgit.repo import TgitError, read_file, retried

KINDS = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
OFS_DELTA, REF_DELTA = 6, 7  # the base: so many bytes further back, or named by its hash
HEAD = 48  # bytes that hold any entry's header: type and size take 10, the base 20
NAMES = 8 + 256 * 4  # where the names begin in an index: after signature, version, counters
CACHE = 32 << 20  # bytes of rebuilt objects kept, all together
CACHE_ONE = 4 << 20  # and none bigger than this
REPOS = 64  # whose indexes are kept
LISTINGS = 10  # tries to read a pack folder that changes under the reader


class BadPack(TgitError):
    """A pack or index that breaks a rule of the format. The message names the file."""


class BadChecksum(BadPack):
    """An index that reads well but isn't the bytes its checksum was made from."""


class Vanished(Exception):
    """The .pack is gone: a gc deleted it. The caller looks at the folder again."""


class Pack:
    """One index, and where its pack is.

    The index is a sorted table: 256 counters (how many names start with a byte up to this
    one), the 20-byte names, their CRCs, their positions, and 8-byte positions for those
    that don't fit in 31 bits.
    """

    def __init__(self, idx, stamp, alone=False):
        """`alone` reads the index without its pack: then only what it says by itself
        (names, positions, CRCs) means anything."""
        self.path = idx.with_suffix(".pack")
        self.stamp = stamp  # (name, size, time) of the index: the same means the same file
        self._serial = next(_serials)
        self._index = data = read_file(idx)

        def bad(why):
            return BadPack(f"{idx}: {why}")

        if len(data) < NAMES + 40 or data[:8] != b"\xfftOc\0\0\0\2":
            raise bad("not a pack index of version 2")
        self._fan = (0, *struct.unpack_from(">256I", data, 8))
        if any(a > b for a, b in zip(self._fan, self._fan[1:])):
            raise bad("its counters fall")
        self.count = self._fan[-1]
        self._offsets = NAMES + 24 * self.count
        self._wide = self._offsets + 4 * self.count
        extra = len(data) - 40 - self._wide
        if extra < 0 or extra % 8 or extra > 8 * self.count:
            raise bad("wrong size")
        self._wide_count = extra // 8
        if hashlib.sha1(memoryview(data)[:-20]).digest() != data[-20:]:
            raise BadChecksum(f"{idx}: wrong checksum")
        if alone:
            self._end = sys.maxsize
            return

        with retried(lambda: open(self.path, "rb"), self.path) as file:
            head = file.read(12)
            size = file.seek(0, 2)
            if size < 32 or head[:4] != b"PACK" or head[4:8] not in (b"\0\0\0\2", b"\0\0\0\3"):
                raise BadPack(f"{self.path}: not a pack of version 2 or 3")
            self._end = file.seek(size - 20)  # where the entries end
            if head[8:] != self.count.to_bytes(4, "big") or file.read(20) != data[-40:-20]:
                raise BadPack(f"{self.path}: does not belong to its index")

    # --- the index -----------------------------------------------------------

    def _name(self, number):
        return self._index[NAMES + 20 * number : NAMES + 20 * number + 20]

    def _rank(self, raw):
        """How many names are smaller than `raw`: a binary search between two counters."""
        low, high = self._fan[raw[0]], self._fan[raw[0] + 1]
        return bisect_left(range(self.count), raw, low, high, key=self._name)

    def _position(self, raw):
        """Where the object with the 20 bytes `raw` starts in the pack, or None."""
        number = self._rank(raw)
        if number == self.count or self._name(number) != raw:
            return None
        return self._offset(number)

    def _offset(self, number):
        """The position the index gives for its `number`th name."""
        (at,) = struct.unpack_from(">I", self._index, self._offsets + 4 * number)
        if at & 0x80000000:
            wide = at & 0x7FFFFFFF
            if wide >= self._wide_count:
                raise BadPack(f"{self.path}: its index has no 64-bit position {wide}")
            (at,) = struct.unpack_from(">Q", self._index, self._wide + 8 * wide)
        return at

    def find(self, oid):
        """Where the object starts, or None."""
        return self._position(bytes.fromhex(oid))

    def oids(self):
        return [self._name(number).hex() for number in range(self.count)]

    def entries(self):
        """[(name, start, end, CRC)] by position, from the index alone: the entries of a
        pack lie one behind another, so each ends where the next one starts."""
        crcs = NAMES + 20 * self.count
        rows = sorted((self._offset(number), number) for number in range(self.count))
        ends = [start for start, _ in rows[1:]] + [self._end]
        found = []
        for (start, number), end in zip(rows, ends):
            if not 12 <= start < end:
                raise BadPack(f"{self.path}: its index has an impossible position {start}")
            (crc,) = struct.unpack_from(">I", self._index, crcs + 4 * number)
            found.append((self._name(number).hex(), start, end, crc))
        return found

    def starting_with(self, prefix):
        found = []
        for number in range(self._rank(bytes.fromhex(prefix.ljust(40, "0"))), self.count):
            name = self._name(number).hex()
            if not name.startswith(prefix):
                break
            found.append(name)
        return found

    # --- the pack ------------------------------------------------------------

    @contextmanager
    def _reading(self, oid):
        """The pack, open for the block; what goes wrong in it names pack and object."""
        try:
            file = retried(lambda: open(self.path, "rb"), self.path)
        except FileNotFoundError:
            raise Vanished(self.path) from None
        try:
            with file:
                yield file
        except (BadPack, delta.BadDelta, zlib.error, IndexError) as e:
            raise BadPack(f"{self.path}: object {oid}: {e}") from e

    def _entry(self, file, at):
        """(type, size, position of the base or None, position of the compressed data)."""
        if not 12 <= at < self._end:
            raise BadPack(f"no entry can start at {at}")
        file.seek(at)
        kind, size, base, used = entry_header(file.read(HEAD), at)
        if kind == REF_DELTA:
            base = self._position(base)
            if base is None:
                raise BadPack(f"the base of the entry at {at} is not in the pack")
        return kind, size, base, at + used

    def _start(self, oid):
        at = self.find(oid)
        if at is None:
            raise BadPack(f"{self.path}: has no object {oid}")
        return at

    def read(self, oid):
        """(kind, content): down the chain to an object stored whole, then up again,
        applying each delta. O(sum of the sizes along the chain), without recursion."""
        with self._reading(oid) as file:
            at = self._start(oid)
            deltas, seen = [], set()
            while (hit := _recall((self._serial, at))) is None:
                if at in seen:
                    raise BadPack("its chain meets itself")
                seen.add(at)
                kind, size, base, data_at = self._entry(file, at)
                if base is None:
                    kind, data = KINDS[kind], inflate(file, data_at, size)[0]
                    if deltas:
                        _remember((self._serial, at), kind, data)
                    break
                deltas.append((at, data_at, size))
                at = base
            else:
                kind, data = hit
            for at, data_at, size in reversed(deltas):
                data = delta.apply(data, inflate(file, data_at, size)[0])
                _remember((self._serial, at), kind, data)
            return kind, data

    def size(self, oid):
        """(kind, size of the content). A delta says the size of its result at its start,
        and the kind is that of the end of its chain."""
        with self._reading(oid) as file:
            at, result, seen = self._start(oid), None, set()
            while at not in seen:
                seen.add(at)
                kind, size, base, data_at = self._entry(file, at)
                if base is None:
                    return KINDS[kind], size if result is None else result
                if result is None:  # 20 bytes hold both numbers
                    result = delta.sizes(inflate(file, data_at, size, first=20)[0])[1]
                at = base
            raise BadPack("its chain meets itself")


# --- one entry -----------------------------------------------------------------


def entry_header(head, at):
    """(type, size, base, length of the header) of the entry at `at`, whose first bytes are
    `head`. The base is a position (OFS_DELTA), a 20-byte name (REF_DELTA) or None.

    An entry starts with type and size (4 bits of it in the first byte, then 7 in each
    next one); a delta then says where its base is. A head that is cut is an IndexError.
    """
    byte = head[0]
    kind, size, used = (byte >> 4) & 7, byte & 15, 1
    while byte & 128:
        if used == 10:
            raise BadPack(f"endless size at {at}")
        byte = head[used]
        size |= (byte & 127) << (7 * used - 3)
        used += 1
    if size >= sys.maxsize:  # zlib can't even be asked for so much
        raise BadPack(f"impossible size {size} at {at}")
    base = None
    if kind == OFS_DELTA:  # the distance back: big end first, each further byte adds 1
        byte = head[used]
        distance, used = byte & 127, used + 1
        while byte & 128 and distance <= at:
            byte = head[used]
            distance, used = ((distance + 1) << 7) | (byte & 127), used + 1
        if not 0 < distance <= at - 12:
            raise BadPack(f"the base of the entry at {at} is outside the pack")
        base = at - distance
    elif kind == REF_DELTA:
        base, used = head[used : used + 20], used + 20
        if len(base) != 20:
            raise IndexError("the name of the base is cut")
    elif kind not in KINDS:
        raise BadPack(f"unknown type {kind} at {at}")
    return kind, size, base, used


def inflate(file, at, size, first=None):
    """(the `size` bytes compressed at `at`, or only the `first` of them, and where the
    compressed data ends, which is only meant if all were asked for).

    Never unpacks more than one byte over `size`, so a small entry can't fill the memory,
    whatever its header claims.
    """
    wanted = size + 1 if first is None else min(first, size)
    stream, out = zlib.decompressobj(), bytearray()
    step = min(wanted + 64, 1 << 16)  # about all of a small entry, in one read
    file.seek(at)
    while not stream.eof and (first is None or len(out) < wanted):
        chunk = stream.unconsumed_tail or file.read(step)
        if not chunk:
            raise BadPack(f"the data at {at} is cut short")
        out += stream.decompress(chunk, max(wanted - len(out), 1))
        if len(out) > size:
            break
    if len(out) > size or (first is None and len(out) != size):
        raise BadPack(f"the data at {at} has not the size its header says")
    return bytes(out), file.tell() - len(stream.unused_data)


# --- what is kept in memory ----------------------------------------------------

_lock = threading.Lock()  # for both tables below
_serials = count()  # tells Packs apart in the keys of _objects
_known = OrderedDict()  # repo folder -> tuple of Packs, the longest unused first
_objects = OrderedDict()  # (serial of a Pack, position) -> (kind, content), the same order
_kept = 0  # bytes of content in _objects


def _recall(key):
    with _lock:
        found = _objects.get(key)
        if found:
            _objects.move_to_end(key)
        return found


def _remember(key, kind, data):
    global _kept
    if len(data) > min(CACHE, CACHE_ONE):
        return
    with _lock:
        if key in _objects:  # another thread was quicker
            return
        _objects[key] = kind, data
        _kept += len(data)
        while _kept > CACHE:
            _, (_, old) = _objects.popitem(last=False)
            _kept -= len(old)


def known(repo):
    """The Packs of `repo`, from memory if its folder was read before."""
    key = os.path.abspath(repo)
    with _lock:
        packs = _known.get(key)
        if packs is not None:
            _known.move_to_end(key)
            return packs
    return look_again(repo)


def look_again(repo):
    """The Packs of `repo`, after reading its pack folder now.

    A listing made while a gc works can miss the new pack and, a moment later, the old one
    too, so "not there" can't rest on one listing. Its Packs count only if a second listing,
    made after opening them, has no new name. Names that go away are harmless: a gc puts its
    new pack in place before it deletes the old ones, so whatever was in a pack that is gone
    is in a pack of the first listing, or in one that is new in the second.
    """
    key = os.path.abspath(repo)
    folder = Path(key, "objects", "pack")
    with _lock:
        old = {pack.stamp: pack for pack in _known.get(key, ())}
    for _ in range(LISTINGS):
        files, error = _listing(folder), None
        try:
            packs = _open_all(folder, files, old)
        except BadPack as e:
            error = e
        if _listing(folder).keys() <= files.keys():
            break
    else:
        raise TgitError(f"{folder} keeps changing: is a gc running over and over?")
    if error:
        raise error
    with _lock:
        _known[key] = packs
        _known.move_to_end(key)
        while len(_known) > REPOS:
            _known.popitem(last=False)
    return packs


def _listing(folder):
    """{name: entry} of the files in `folder` that can belong to a pack. Git names some
    loose-*, and a `git repack` at work has names with a dot in front, which don't count."""
    try:
        with os.scandir(folder) as found:
            return {
                entry.name: entry
                for entry in found
                if entry.name.endswith((".idx", ".pack"))
                and not entry.name.startswith(".")
                and entry.is_file()
            }
    except (FileNotFoundError, NotADirectoryError):
        return {}


def _open_all(folder, files, old):
    """A Pack for each index in `files` that has its pack, taken from `old` if unchanged.
    One that is gone by now is left out.

    What is opened goes into `old`, so the next try has less to do and a shorter time in
    which the folder can change.
    """
    packs = []
    for name in sorted(files):
        if name.endswith(".idx") and name[:-4] + ".pack" in files:
            try:
                status = files[name].stat()
                stamp = (name, status.st_size, status.st_mtime_ns)
                pack = old[stamp] = old.get(stamp) or Pack(folder / name, stamp)
            except FileNotFoundError:
                continue
            packs.append(pack)
    return tuple(packs)
