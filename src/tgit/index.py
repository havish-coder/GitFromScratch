"""The index (staging area): which blob each path of the next commit holds.

On disk it is Git's index, version 2: a 12-byte header, the entries, then the SHA-1 of
everything before it. An entry has a stage: 0 is a normal one; 1, 2 and 3 are the base,
ours and theirs of a conflict. Invariant: entries are sorted by (path bytes, stage), a path
has either one stage-0 entry or one or more conflict stages, and no path is both a file and
a folder.
"""

import hashlib
import ntpath
import os
import struct
from collections import namedtuple
from pathlib import Path

from tgit.objects import write_object
from tgit.repo import TgitError, fold, locked, read_file, refuse_unfinished_switch

Entry = namedtuple("Entry", "oid size ctime_ns mtime_ns")

# ctime s, ns, mtime s, ns, dev, ino, mode, uid, gid, size, hash, flags; then the path.
FIXED = struct.Struct(">10I20sH")
MODE = 0o100644
LOW_32_BITS = 0xFFFFFFFF
LONG_NAME = 0xFFF  # the 12-bit length field's maximum: "look for the NUL instead"


def check_path(path):
    """Raise if a part of `path` is empty, ".", "..", ".git", ".tgit", "git~1" or "tgit~1"
    (in any case), holds a backslash or colon, or is a name Windows reserves."""
    for name in path.decode("utf-8").split("/"):
        if (
            name.lower() in ("", ".", "..", ".git", ".tgit", "git~1", "tgit~1")
            or "\\" in name
            or ":" in name
            or ntpath.isreserved(name)
        ):
            raise TgitError(f"unsupported path: {path.decode('utf-8')!r}")


def quote(path):
    """Git's quoting. check_path already refused every other byte that would need it."""
    if all(byte < 0x7F for byte in path):
        return path
    return b'"%s"' % b"".join(bytes([b]) if b < 0x7F else b"\\%03o" % b for b in path)


def folders(path):
    """The folders above `path`: b"a/b/c" gives b"a" and b"a/b"."""
    parts = path.split(b"/")
    return [b"/".join(parts[:end]) for end in range(1, len(parts))]


def _inside_a_file(paths):
    """The first path lying below another path in `paths`, or None."""
    present = set(paths)  # not only neighbours: b"a-b" sorts between b"a" and b"a/x"
    return next((p for p in paths if any(f in present for f in folders(p))), None)


def check_case(paths):
    """Windows can't hold two files or folders whose names differ only in case."""
    spellings = {}
    for path in paths:
        for name in (*folders(path), path):
            text = name.decode("utf-8")
            if spellings.setdefault(fold(text), text) != text:
                raise TgitError(f"{text} and {spellings[fold(text)]} differ only in case")


def check_paths(paths):
    """Raise unless all of `paths` can be files in one Windows folder tree."""
    paths = list(paths)
    check_case(paths)
    inside = _inside_a_file(paths)
    if inside:
        raise TgitError(f"{inside.decode('utf-8')} is inside a file")


# --- the file ------------------------------------------------------------------


def _entry_size(path_length):
    """An entry is padded with 1 to 8 NULs to a multiple of 8 bytes."""
    return (FIXED.size + path_length + 8) // 8 * 8


def read_index(repo):
    """Return {path: Entry} in index order. Refuses conflicts, so that no command can
    ignore one by accident."""
    entries, conflicts = read_stages(repo)
    if conflicts:
        paths = "".join(f"\t{quote(path).decode()}\n" for path in conflicts)
        raise TgitError(f"unresolved conflicts:\n{paths}Fix them, then `tgit add` them.")
    return entries


def read_stages(repo):
    """(entries, conflicts), each in path order: {path: Entry} and {path: (base, ours,
    theirs)}, hashes or None. No file means empty; a doubtful one is fatal."""
    try:
        data = read_file(repo / "index")
    except FileNotFoundError:
        return {}, {}
    try:
        return _parse(data)
    except (struct.error, IndexError, ValueError) as e:
        raise TgitError(f"damaged index: {e}") from e


def _parse(data):
    body, checksum = data[:-20], data[-20:]
    if hashlib.sha1(body).digest() != checksum:
        raise TgitError("damaged index: bad checksum")
    signature, version, count = struct.unpack_from(">4sII", body)
    if signature != b"DIRC" or version != 2:
        raise TgitError("unsupported index: only version 2 is read")

    entries, conflicts, at, previous = {}, {}, 12, (b"", 0)
    for _ in range(count):
        cs, cns, ms, mns, _, _, mode, _, _, size, oid, flags = FIXED.unpack_from(body, at)
        start = at + FIXED.size
        length = flags & LONG_NAME
        if length == LONG_NAME:
            length = body.index(b"\0", start) - start
        path = body[start : start + length]
        at += _entry_size(length)
        if body[start + length : at] != bytes(at - start - length):
            raise TgitError("damaged index: truncated or badly padded entry")
        check_path(path)
        if flags & 0xC000:
            raise TgitError(f"unsupported index: special flag on {path.decode()}")
        stage = flags >> 12
        if mode != MODE:
            raise TgitError(f"unsupported index: mode {mode:o} on {path.decode()}")
        if not path or (path, stage) <= previous or (stage and path in entries):
            raise TgitError("damaged index: paths out of order or repeated")
        previous = (path, stage)
        if stage:
            conflicts.setdefault(path, [None] * 3)[stage - 1] = oid.hex()
        else:
            entries[path] = Entry(oid.hex(), size, cs * 10**9 + cns, ms * 10**9 + mns)

    # Extensions are optional only if their name starts with an uppercase letter.
    while at < len(body):
        name, length = struct.unpack_from(">4sI", body, at)
        at += 8 + length
        if not b"A" <= name[:1] <= b"Z" or at > len(body):
            raise TgitError("unsupported or damaged index extension")

    inside = _inside_a_file([*entries, *conflicts])
    if inside:
        raise TgitError(f"damaged index: {inside.decode()} is inside a file")
    return entries, {path: tuple(three) for path, three in conflicts.items()}


def _time(ns):
    seconds, nanoseconds = divmod(ns, 10**9)
    return seconds & LOW_32_BITS, nanoseconds


def index_bytes(entries, conflicts={}):
    """{path: Entry} and {path: (base, ours, theirs)} as the bytes of an index file. A
    conflict stage holds only a hash: its stat fields are zero."""
    rows = [(path, 0, e) for path, e in entries.items()]
    rows += [
        (path, stage, Entry(oid, 0, 0, 0))
        for path, three in conflicts.items()
        for stage, oid in enumerate(three, 1)
        if oid
    ]
    chunks = [struct.pack(">4sII", b"DIRC", 2, len(rows))]
    for path, stage, e in sorted(rows):
        fixed = FIXED.pack(
            *_time(e.ctime_ns),
            *_time(e.mtime_ns),
            0,  # dev
            0,  # ino
            MODE,
            0,  # uid
            0,  # gid
            e.size & LOW_32_BITS,
            bytes.fromhex(e.oid),
            min(len(path), LONG_NAME) | stage << 12,
        )
        chunks.append((fixed + path).ljust(_entry_size(len(path)), b"\0"))
    body = b"".join(chunks)
    return body + hashlib.sha1(body).digest()


# --- add -----------------------------------------------------------------------


def is_repository(folder):
    """Whether `folder` is the root of a Git or tgit repository."""
    git = folder / ".git"
    if git.is_file():  # a worktree or submodule keeps a pointer file instead of a folder
        with git.open("rb") as f:
            return f.read(7) == b"gitdir:"
    return (git / "HEAD").exists() or (folder / ".tgit" / "HEAD").exists()


def _check_on_disk(path):
    """Refuse what the index can't record: links, and folders that are other repositories."""
    if path.is_symlink() or path.is_junction():  # before is_dir(), which follows links
        raise TgitError(f"symlinks and junctions are not supported: {path}")
    if path.is_dir() and is_repository(path):
        raise TgitError(f"another repository is inside this one: {path}")


def _resolve(root, cwd, arg):
    """Return the path `arg` names, which must be inside `root` and spelled as on disk."""
    if not arg or "[" in arg:  # Git reads [ab] as a pattern
        raise TgitError(f"unsupported path: {arg!r}")
    target = Path(os.path.normpath(os.path.join(cwd, arg)))
    try:
        parts = target.relative_to(root).parts
    except ValueError:
        raise TgitError(f"{arg} is outside the repository") from None
    if parts:
        check_path("/".join(parts).encode("utf-8"))
    path = root
    for part in parts:
        folder, path = path, path / part
        if os.path.lexists(path):
            # Windows also finds a file by another case or a short 8.3 name.
            if part not in os.listdir(folder):
                raise TgitError(f"{arg}: the name on disk is spelled differently")
            _check_on_disk(path)
    return path


def _files(target):
    """Yield the file at `target`, or every file listed below it. Apart from .git and .tgit,
    no listed name is skipped: one Windows can't hold normally is fatal."""
    if not target.is_dir():
        if os.path.lexists(target):
            yield target
        return
    pending = [target]  # a loop: deep trees must not hit Python's recursion limit
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as listing:
            children = list(listing)
        for child in children:
            if child.name.lower() in (".git", ".tgit"):
                continue
            # Checked first: asking the disk about "a." would answer for "a".
            check_path(child.name.encode("utf-8"))
            path = folder / child.name
            _check_on_disk(path)
            if child.is_dir(follow_symlinks=False):
                pending.append(path)
            else:
                yield path


def _check_renames(tracked, found):
    """Refuse a file or folder now spelled in another case than the index has it."""
    spellings = {
        fold(name.decode("utf-8")): name.decode("utf-8")
        for path in tracked
        for name in (*folders(path), path)
    }
    for path in found:
        for name in (*folders(path), path):
            text = name.decode("utf-8")
            before = spellings.get(fold(text), text)
            if before != text:
                raise TgitError(
                    f"{before} is tracked, but the name on disk is {text}: "
                    "rename it back, then add"
                )


def new_entry(file, oid):
    """The entry for `file` as it is on disk now, holding blob `oid`."""
    stat = file.stat()
    # Linux has no time of birth here; Git itself uses the time of the last change there.
    born = getattr(stat, "st_birthtime_ns", stat.st_ctime_ns)
    return Entry(oid, stat.st_size, born, stat.st_mtime_ns)


def add(repo, cwd, args):
    """Make the index match the disk at and below each argument, or change nothing. This
    resolves the conflicts there, markers or not; other conflicts stay. So adding only what is
    below a conflicted path that is now a folder is refused (Git drops that conflict).

    The lock is taken before the index is read, so no other writer's change can be lost.
    Every argument and name is checked before the first blob is stored. A file that then
    can't be read leaves the index unchanged, though earlier blobs stay stored.
    """
    if not args:
        raise TgitError("nothing to add: name a file or folder")
    root = Path(os.path.realpath(repo.parent))
    cwd = os.path.realpath(cwd)  # gives the on-disk spelling even after `cd SRC`
    with locked(repo / "index") as replace:
        refuse_unfinished_switch(repo)
        old, conflicts = read_stages(repo)
        tracked = [*old, *conflicts]
        # Size 0 makes Git compare content: these files were not looked at just now.
        new = {path: entry._replace(size=0) for path, entry in old.items()}
        unresolved = dict(conflicts)
        found = {}
        for arg in args:
            target = _resolve(root, cwd, arg)
            name = "/".join(target.relative_to(root).parts).encode("utf-8")
            folder_only = arg.endswith(("/", "\\", "/.", "\\."))
            exists = os.path.lexists(target)
            if folder_only and exists and not target.is_dir():
                raise TgitError(f"{arg} is not a folder")
            # "." inside a folder means what is in it, not the conflicted file it once was.
            inside_only = folder_only or (arg == "." and target.is_dir())
            replaced = [
                path
                for path in tracked
                if not name
                or path.startswith(name + b"/")
                or (path == name and not (inside_only if path in conflicts else folder_only))
            ]
            if not exists and not replaced:
                raise TgitError(f"{arg} did not match any files")
            for path in replaced:
                new.pop(path, None)
                unresolved.pop(path, None)
            for file in _files(target):
                path = file.relative_to(root).as_posix().encode("utf-8")
                for parent in folders(path):  # a file that is now a folder leaves the index
                    new.pop(parent, None)
                found[path] = file
        parents = {folder for path in found for folder in folders(path)}
        for path in unresolved:
            if path in parents:
                text = path.decode("utf-8")
                raise TgitError(f"a folder now stands where the conflict is: add '{text}' itself")
        _check_renames(tracked, found)
        check_case([*tracked, *found])

        for path, file in found.items():
            # Stat before reading: an edit in between then shows as a change.
            entry = new_entry(file, None)
            new[path] = entry._replace(oid=write_object(repo, "blob", file.read_bytes()))
        replace(index_bytes(new, unresolved))


# --- ls-files ------------------------------------------------------------------


def ls_files(repo, cwd):
    """(path relative to `cwd`, stage, hash) for what is under `cwd`, in index order."""
    try:
        folder = Path(os.path.realpath(cwd)).relative_to(os.path.realpath(repo.parent))
    except ValueError:  # reached through a junction that leads elsewhere
        raise TgitError("the current folder is outside the repository") from None
    prefix = "".join(f"{part}/" for part in folder.parts).encode("utf-8")
    entries, conflicts = read_stages(repo)
    rows = [(path, 0, entry.oid) for path, entry in entries.items()]
    rows += [
        (path, stage, oid)
        for path, three in conflicts.items()
        for stage, oid in enumerate(three, 1)
        if oid
    ]
    return [
        (path[len(prefix) :], stage, oid)
        for path, stage, oid in sorted(rows)
        if path.startswith(prefix)
    ]
