"""The object store: blobs, trees and commits, byte-compatible with Git.

An object's name is the SHA-1 of b"<type> <size>\\0<content>". `repo` is the path of .tgit.
It is stored loose, as a file of its own, or in a pack, and nothing outside tells which.
"""

import hashlib
import os
import re
import tempfile
import zlib

from tgit import packfile
from tgit.repo import TgitError, read_file, retried

HEADER = re.compile(rb"(blob|tree|commit|tag) (0|[1-9][0-9]*)\x00")
FOLDER_MODE = b"40000"  # stored without a leading zero; fsck complains otherwise
FILE_MODE = b"100644"
LOOKS = 5  # times the pack folder is read again while packs vanish under the reader


def _with_header(kind, data):
    return b"%s %d\x00%s" % (kind.encode(), len(data), data)


def hash_object(kind, data):
    return hashlib.sha1(_with_header(kind, data)).hexdigest()


def _object_path(repo, oid):
    # Checked before any path is built, so a "hash" can never point outside objects/.
    if not re.fullmatch("[0-9a-f]{40}", oid):
        raise TgitError(f"not a valid object name: {oid}")
    return repo / "objects" / oid[:2] / oid[2:]


# --- where an object is ----------------------------------------------------------


def _find(repo, oid, from_pack, from_loose):
    """The one order of looking: the packs read before, the loose file, then the packs as
    they are now. None if it is nowhere.

    A gc puts its pack in place before it deletes anything, so an object that is stored
    can't slip through, whenever the gc runs. from_loose(path) gives None if there is no file.
    """
    path = _object_path(repo, oid)
    for pack in packfile.known(repo):
        if pack.find(oid) is not None:
            try:
                return from_pack(pack)
            except packfile.Vanished:
                pass
    result = from_loose(path)
    if result is not None:
        return result
    for _ in range(LOOKS):
        vanished = False
        for pack in packfile.look_again(repo):
            if pack.find(oid) is not None:
                try:
                    return from_pack(pack)
                except packfile.Vanished:
                    vanished = True
        if not vanished:
            return None
    raise TgitError(f"the packs keep vanishing while looking for {oid}")


def has(repo, oid):
    """Whether the object is stored, without reading it."""

    def packed(pack):
        if not os.path.exists(pack.path):  # its index is from memory: is it still true?
            raise packfile.Vanished(pack.path)
        return True

    return _find(repo, oid, packed, lambda path: os.path.isfile(path) or None) is not None


def size(repo, oid):
    """(kind, size of the content), unpacking only the beginning. Nothing is verified."""
    found = _find(repo, oid, lambda pack: pack.size(oid), lambda path: _loose_size(path, oid))
    if found is None:
        raise TgitError(f"object not found: {oid}")
    return found


def _loose_size(path, oid):
    stream, head = zlib.decompressobj(), b""
    if not os.path.isfile(path):
        return None
    try:
        with retried(lambda: open(path, "rb"), path) as f:
            while b"\0" not in head and len(head) < 64:
                chunk = stream.unconsumed_tail or f.read(512)
                if not chunk:
                    break
                head += stream.decompress(chunk, 64 - len(head))
    except FileNotFoundError:
        return None
    except zlib.error as e:
        raise TgitError(f"corrupt object {oid}: {e}") from e
    header = HEADER.match(head)
    if not header:
        raise TgitError(f"corrupt object {oid}: bad header")
    return header[1].decode(), int(header[2])


def starting_with(repo, prefix):
    """All stored names that begin with `prefix` (2 to 40 hex digits), sorted."""
    if not re.fullmatch("[0-9a-f]{2,40}", prefix):
        raise TgitError(f"not a valid object name: {prefix}")
    # Loose first: what a gc takes away meanwhile is in its pack by the time of look_again.
    try:
        names = os.listdir(repo / "objects" / prefix[:2])
    except (FileNotFoundError, NotADirectoryError):
        names = []
    found = {
        prefix[:2] + name
        for name in names
        if re.fullmatch("[0-9a-f]{38}", name) and name.startswith(prefix[2:])
    }
    for pack in packfile.look_again(repo):
        found.update(pack.starting_with(prefix))
    return sorted(found)


def write_object(repo, kind, data):
    """Store an object and return its name.

    Name equals content hash, so a file that is already there is right. A new one appears
    by rename, so a crash never leaves half an object under a real name. If another writer
    stores the same object at the same moment, either copy may win: both are right.
    """
    oid = hash_object(kind, data)
    if has(repo, oid):
        return oid
    path = _object_path(repo, oid)
    path.parent.mkdir(exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix="tmp_obj_", dir=path.parent)

    def place():
        try:
            os.replace(temp, path)  # Windows refuses while someone has `path` open
        except (FileExistsError, PermissionError):
            if not path.exists():
                raise  # the temp file is held for a moment: retried() tries again

    try:
        with os.fdopen(handle, "wb") as f:
            f.write(zlib.compress(_with_header(kind, data)))
        retried(place, path)
    finally:
        try:
            os.unlink(temp)  # already gone if the rename happened
        except OSError:
            pass  # a leftover temp file must not hide success or the real error
    return oid


def read_object(repo, oid):
    """Return (kind, data), only if it has the hash that is its name, wherever it is stored."""

    def packed(pack):
        kind, data = pack.read(oid)
        if hash_object(kind, data) != oid:
            raise TgitError(f"corrupt object {oid}: hash mismatch in {pack.path}")
        return kind, data

    found = _find(repo, oid, packed, lambda path: _read_loose(path, oid))
    if found is None:
        raise TgitError(f"object not found: {oid}")
    return found


def _read_loose(path, oid):
    """(kind, data) of a loose file, only if it is exactly one zlib stream, and header, size
    and hash all agree with the name. None if there is no file."""
    if not os.path.isfile(path):
        return None
    stream = zlib.decompressobj()
    try:
        raw = stream.decompress(read_file(path))
    except FileNotFoundError:  # a gc took it just now: it is in a pack
        return None
    except zlib.error as e:
        raise TgitError(f"corrupt object {oid}: {e}") from e
    if not stream.eof:  # decompressobj does not raise for a file cut short
        raise TgitError(f"corrupt object {oid}: truncated")
    if stream.unused_data:
        raise TgitError(f"corrupt object {oid}: garbage after the zlib data")
    header = HEADER.match(raw)
    if not header:
        raise TgitError(f"corrupt object {oid}: bad header")
    data = raw[header.end() :]
    if header[2] != b"%d" % len(data):
        raise TgitError(f"corrupt object {oid}: wrong size")
    if hashlib.sha1(raw).hexdigest() != oid:
        raise TgitError(f"corrupt object {oid}: hash mismatch")
    return header[1].decode(), data


def read_blob(repo, oid):
    """The bytes of blob `oid`: TgitError if the object is something else."""
    kind, data = read_object(repo, oid)
    if kind != "blob":
        raise TgitError(f"{oid} is a {kind}, not a blob")
    return data


def require(repo, oid, expected):
    """Raise unless `oid` is a stored object of type `expected`."""
    kind, _ = read_object(repo, oid)
    if kind != expected:
        raise TgitError(f"{oid} is a {kind}, not a {expected}")


# --- trees ---------------------------------------------------------------------


def tree_content(entries):
    """Build tree bytes from (mode, name, oid) entries, with mode and name as bytes.

    Git's order is by raw name bytes, a folder comparing as if it ended in "/".
    The same folder must always give the same bytes, or it would get two hashes.
    """
    ordered = sorted(entries, key=lambda e: e[1] + (b"/" if e[0] == FOLDER_MODE else b""))
    return b"".join(b"%s %s\x00%s" % (mode, name, bytes.fromhex(oid)) for mode, name, oid in ordered)


def parse_tree(data):
    """Yield (mode, name, oid). The 20 hash bytes are raw, so scan; never split on them."""
    start = 0
    while start < len(data):
        space = data.find(b" ", start)
        nul = data.find(b"\x00", space + 1)
        end = nul + 21
        if space < 0 or nul < 0 or end > len(data):
            raise TgitError("corrupt tree: truncated entry")
        mode, name = data[start:space], data[space + 1 : nul]
        # Checked by pattern: int() alone would accept signs, spaces and "0o".
        if not re.fullmatch(rb"[0-7]+", mode) or not name:
            raise TgitError("corrupt tree: bad mode or empty name")
        yield mode, name, data[nul + 1 : end].hex()
        start = end


def write_tree(repo, files):
    """Store {path: blob name} as trees and return the root's name.

    A tree names its subtrees by hash, so every folder is written before its parent.
    All blobs are checked first: a tree must never point at a missing object.
    """
    for oid in set(files.values()):
        if read_object(repo, oid)[0] != "blob":
            raise TgitError(f"{oid} is not a blob")

    folders = {b"": []}  # folder path -> its tree entries
    for path, oid in files.items():
        folder, _, name = path.rpartition(b"/")
        missing = folder
        while missing not in folders:
            folders[missing] = []
            missing = missing.rpartition(b"/")[0]
        folders[folder].append((FILE_MODE, name, oid))

    # Reverse order puts b"a/b" before b"a", and the root b"" last.
    for folder in sorted(folders, reverse=True):
        oid = write_object(repo, "tree", tree_content(folders[folder]))
        if folder:
            parent, _, name = folder.rpartition(b"/")
            folders[parent].append((FOLDER_MODE, name, oid))
    return oid


# --- commits -------------------------------------------------------------------


def format_offset(minutes):
    """Minutes east of UTC as "+hhmm" or "-hhmm"."""
    # Split the absolute value: divmod(-210, 60) would give (-4, 30), not -03:30.
    hours, rest = divmod(abs(minutes), 60)
    return f"{'-' if minutes < 0 else '+'}{hours:02}{rest:02}"
