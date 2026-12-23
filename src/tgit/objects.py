"""The object store: blobs, trees and commits, byte-compatible with Git.

An object's name is the SHA-1 of b"<type> <size>\\0<content>". `repo` is the path of .tgit.
"""

import hashlib
import os
import re
import tempfile
import time
import zlib
from datetime import datetime

from tgit.repo import TgitError

HEADER = re.compile(rb"(blob|tree|commit|tag) (0|[1-9][0-9]*)\x00")
FOLDER_MODE = b"40000"  # stored without a leading zero; fsck complains otherwise
FILE_MODE = b"100644"
# Git trims these from both ends of a name or email before hashing: control
# characters, space and some punctuation.
IDENTITY_TRIM = "".join(map(chr, range(1, 33))) + "\"',:;<>\\"


def _with_header(kind, data):
    return b"%s %d\x00%s" % (kind.encode(), len(data), data)


def hash_object(kind, data):
    return hashlib.sha1(_with_header(kind, data)).hexdigest()


def _object_path(repo, oid):
    # Checked before any path is built, so a "hash" can never point outside objects/.
    if not re.fullmatch("[0-9a-f]{40}", oid):
        raise TgitError(f"not a valid object name: {oid}")
    return repo / "objects" / oid[:2] / oid[2:]


def write_object(repo, kind, data):
    """Store an object and return its name.

    Name equals content hash, so an existing file is never rewritten. A new one appears
    by rename, so a crash never leaves half an object under a real name.
    """
    oid = hash_object(kind, data)
    path = _object_path(repo, oid)
    if path.exists():
        return oid
    path.parent.mkdir(exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix="tmp_obj_", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(zlib.compress(_with_header(kind, data)))
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise
    return oid


def read_object(repo, oid):
    """Return (kind, data), only if header, size and hash all agree with the name."""
    path = _object_path(repo, oid)
    if not path.is_file():
        raise TgitError(f"object not found: {oid}")
    try:
        raw = zlib.decompress(path.read_bytes())
    except zlib.error as e:
        raise TgitError(f"corrupt object {oid}: {e}") from e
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


def _check_date(variable, date):
    """Git rewrites some dates before hashing (it even swaps "-0001" for the local zone).

    Only the form Git keeps unchanged is accepted.
    """
    match = re.fullmatch("(?:0|[1-9][0-9]{0,11}) [+-]([0-9]{2})([0-5][0-9])", date)
    if not match or int(match[1]) * 60 + int(match[2]) > 14 * 60 or date.endswith(("-0000", "-0001")):
        raise TgitError(
            f"{variable} must be '<seconds> <+hhmm or -hhmm>' "
            f"(like '1700000000 +0530', at most 14 hours), got: {date}"
        )


def _person(role):
    """The "Name <email> seconds zone" text for AUTHOR or COMMITTER, from Git's variables."""
    values = []
    for field in ("NAME", "EMAIL"):
        variable = f"GIT_{role}_{field}"
        # Git tidies identity before hashing; skipping that would change the hash.
        value = os.environ.get(variable, "").strip(IDENTITY_TRIM)
        if not value:
            raise TgitError(f"{role.lower()} {field.lower()} is unknown: set {variable}")
        if any(c in value for c in "<>\n"):  # these would break the line's structure
            raise TgitError(f"{variable} must not contain <, > or a newline")
        values.append(value)

    date = os.environ.get(f"GIT_{role}_DATE")
    if date is None:
        date = _now()
    else:
        _check_date(f"GIT_{role}_DATE", date)
    return f"{values[0]} <{values[1]}> {date}"


def _now():
    seconds = int(time.time())
    offset = datetime.fromtimestamp(seconds).astimezone().utcoffset()
    minutes = int(offset.total_seconds()) // 60
    return f"{seconds} {format_offset(minutes)}"


def commit_content(tree, parents, message):
    """Header lines, a blank line, then the message ending in one newline unless empty."""
    lines = [f"tree {tree}"]
    lines += [f"parent {parent}" for parent in parents]
    lines += [f"author {_person('AUTHOR')}", f"committer {_person('COMMITTER')}"]
    if message and not message.endswith("\n"):
        message += "\n"
    return ("\n".join(lines) + "\n\n" + message).encode("utf-8")
