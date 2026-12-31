"""Moving objects between two repos: what is missing, packing it, and receiving it.

One idea carries everything: a dict `complete` = {hash: kind} whose every entry has its
whole history present. The stream is b"TGITOBJ1\\n", then records of 20 raw hash bytes,
4 length bytes and the zlib data, then 20 zero bytes and the number of records.
"""

import hashlib
import re
import sys
import zlib
from collections import namedtuple

from tgit import objects
from tgit.history import parse_commit
from tgit.objects import write_object
from tgit.repo import TgitError, read_file

MAGIC = b"TGITOBJ1\n"
# Bytes of the stream, bytes of one object, content bytes of all objects, records.
# None = no limit.
Limits = namedtuple("Limits", "stream object total count")
# Never checked out, in any case spelling: paths that leave the folder or reach into a
# repository. git~1 is Windows' short name for .git, tgit~1 for .tgit.
UNSAFE_NAMES = {b".", b"..", b".git", b".tgit", b"git~1", b"tgit~1"}


class BadStream(TgitError):
    """A stream that is malformed or would leave a gap in the history."""


class TooLarge(BadStream):
    """A limit was passed."""


# --- the graph -----------------------------------------------------------------


def _links(oid, kind, data):
    """Yield the (kind, hash) pairs an object names. Anything unreadable is a TgitError."""
    try:
        if kind == "commit":
            commit = parse_commit(oid, data)
            yield "tree", commit.tree
            for parent in commit.parents:
                yield "commit", parent
        elif kind == "tree":
            for mode, _, entry in objects.parse_tree(data):
                if mode not in (objects.FILE_MODE, objects.FOLDER_MODE):
                    raise TgitError(f"unsupported tree mode: {mode.decode()}")
                yield ("tree" if mode == objects.FOLDER_MODE else "blob"), entry
    except ValueError as e:  # not UTF-8, or a number too long for int()
        raise TgitError(f"corrupt {kind} {oid}: {e}") from e


def _walk(repo, start, complete, read_blobs=False):
    """Add what the (kind, hash) `start` reaches in the store to `complete`.

    Post-order: an object enters only after everything it names, so `complete` stays true
    even if an error stops the walk halfway. O(objects + links), without recursion.
    Blobs are only named, not read, unless `read_blobs`: ours are known to be there.
    """
    stack = [(*start, False)]  # True: all it names is complete by now
    while stack:
        kind, oid, expanded = stack.pop()
        if oid in complete:
            if complete[oid] != kind:  # every link is popped, so every kind is checked
                raise TgitError(f"{oid} is a {complete[oid]}, not a {kind}")
        elif expanded or (kind == "blob" and not read_blobs):
            complete[oid] = kind
        else:
            actual, data = objects.read_object(repo, oid)
            if actual != kind:
                raise TgitError(f"{oid} is a {actual}, not a {kind}")
            # Distinct links only: a hostile tree may repeat one entry millions of times.
            links = dict.fromkeys(_links(oid, kind, data))
            stack.append((kind, oid, True))
            stack += [(k, o, False) for k, o in reversed(links) if complete.get(o) != k]


def reachable(repo, tips):
    """{hash: kind} of everything the commits `tips` reach, each after all it names."""
    complete = {}
    for tip in tips:
        _walk(repo, ("commit", tip), complete)
    return complete


def missing(repo, wants, haves):
    """reachable(wants) - reachable(haves), in the order a stream needs."""
    had = {}
    for have in haves:
        try:
            _walk(repo, ("commit", have), had)
        except TgitError:  # unknown, no commit, or a gap: what is in `had` still holds
            pass
    return [oid for oid in reachable(repo, wants) if oid not in had]


# --- the stream ----------------------------------------------------------------


def _compressed(repo, oid):
    """The object as one zlib stream: a loose file as it is, a packed object anew."""
    try:
        return read_file(objects._object_path(repo, oid))
    except FileNotFoundError:  # in a pack, perhaps since a gc just now
        return zlib.compress(objects._with_header(*objects.read_object(repo, oid)))


def pack(repo, oids):
    """Yield the stream of these objects, holding one at a time."""
    yield MAGIC
    count = 0
    for oid in oids:
        data = _compressed(repo, oid)
        yield bytes.fromhex(oid) + len(data).to_bytes(4, "big")
        yield data
        count += 1
    yield bytes(20) + count.to_bytes(4, "big")


def _unpack(data, limit):
    """(kind, content, whole) of one zlib object, never unpacking more than it claims."""
    stream = zlib.decompressobj()
    try:
        whole = stream.decompress(data, 32)  # enough for the header
        header = objects.HEADER.match(whole)
        if not header or header[1] == b"tag":
            raise BadStream("bad object header")
        size = int(header[2])
        if limit is not None and size > limit:
            raise TooLarge(f"object of {size} bytes")
        total = header.end() + size
        if len(whole) > total or total >= sys.maxsize:
            raise BadStream("wrong object size")
        # +1 lets zlib reach its end mark, and is never 0, which would mean "no limit".
        whole += stream.decompress(stream.unconsumed_tail, total - len(whole) + 1)
    except zlib.error as e:
        raise BadStream(f"bad zlib data: {e}") from e
    if not stream.eof or len(whole) != total or stream.unused_data:
        raise BadStream("wrong object size or zlib data")
    return header[1].decode(), whole[header.end() :], whole


def _records(file, limits):
    """Yield (hash, kind, content) from the file's position: format, limits and hashes hold."""
    start = file.tell()
    end = file.seek(0, 2)
    file.seek(start)
    if limits.stream is not None and end - start > limits.stream:
        raise TooLarge(f"stream of {end - start} bytes")

    def take(length):
        # Compared first: read(n) reserves n bytes, whatever the file holds.
        if length > end - file.tell():
            raise BadStream("stream is cut short")
        return file.read(length)

    if take(len(MAGIC)) != MAGIC:
        raise BadStream("not an object stream")
    count = unpacked = 0
    while (raw := take(20)) != bytes(20):
        count += 1
        if limits.count is not None and count > limits.count:
            raise TooLarge(f"more than {limits.count} objects")
        limit = limits.object
        if limits.total is not None:  # what is left of it, so it stops before unpacking
            left = limits.total - unpacked
            limit = left if limit is None else min(limit, left)
        kind, content, whole = _unpack(take(int.from_bytes(take(4), "big")), limit)
        unpacked += len(content)
        if hashlib.sha1(whole).digest() != raw:
            raise BadStream(f"wrong hash: {raw.hex()}")
        yield raw.hex(), kind, content
    if int.from_bytes(take(4), "big") != count or file.tell() != end:
        raise BadStream("wrong end of stream")


def _check_tree(data):
    """A received tree must be exactly as Git writes it, with names safe to check out."""
    names, last = set(), b""
    for mode, name, _ in objects.parse_tree(data):
        if name in names or b"/" in name or name.lower() in UNSAFE_NAMES:
            raise BadStream(f"bad name in tree: {name!r}")
        names.add(name)
        key = name + (b"/" if mode == objects.FOLDER_MODE else b"")  # as in tree_content
        if key <= last:
            raise BadStream("tree is not in Git's order")
        last = key


def _need(repo, kind, oid, complete):
    """`oid` must be a `kind` with its whole history: in `complete`, or completable from
    what is stored."""
    if not re.fullmatch("[0-9a-f]{40}", oid):
        raise BadStream(f"not a valid object name: {oid}")
    try:
        _walk(repo, (kind, oid), complete, read_blobs=True)
    except TgitError as e:
        raise BadStream(f"gap or wrong type in the history: {e}") from e


def receive(repo, file, wants, tips, limits):
    """Store the stream in `file` and return the number of new objects.

    The first pass stores nothing, so a refused stream changes nothing. Its rule: all a
    record names is complete before the record is. Only `tips` are trusted to be complete;
    loose leftovers are walked.
    """
    start = file.tell()
    complete, seen = reachable(repo, tips), set()
    for oid, kind, data in _records(file, limits):
        if oid in seen:
            raise BadStream(f"repeated object: {oid}")
        seen.add(oid)
        if objects.has(repo, oid):
            objects.read_object(repo, oid)  # never rest on a damaged copy
        try:
            if kind == "tree":
                _check_tree(data)
            for link_kind, link in _links(oid, kind, data):
                _need(repo, link_kind, link, complete)
        except BadStream:
            raise
        except TgitError as e:
            raise BadStream(f"bad object {oid}: {e}") from e
        complete[oid] = kind
    for want in wants:
        _need(repo, "commit", want, complete)

    file.seek(start)
    new = 0
    for oid, kind, data in _records(file, limits):
        was_there = objects.has(repo, oid)
        write_object(repo, kind, data)
        new += not was_there
    return new
