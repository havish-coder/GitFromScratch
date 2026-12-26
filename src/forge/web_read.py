"""Reading a bare repo for the web pages: files only, no HTTP, no database, no HTML.

The invariant: a commit is only found if a branch reaches it, so leftovers of refused pushes
stay hidden. The content of a repo is anyone's: no answer uses recursion, sizes are looked
up before a large blob is unpacked, and a damaged object is a TgitError.
"""

import functools
import heapq
import itertools
import re
import zlib
from collections import namedtuple

from tgit.diff import TooDifferent, is_binary, split_lines, unified
from tgit.history import read_commit, topological, walk
from tgit.objects import FOLDER_MODE, HEADER, parse_tree, read_blob, read_object
from tgit.refs import FULL_HASH, branches, read_head
from tgit.repo import TgitError
from tgit.worktree import MAX_FILES, MAX_PATHS

MAX_FILE = 1024 * 1024  # a larger file isn't shown
LOOK_BACK = 1000  # commits that last_changes looks at
MAX_READ = 1_000_000  # tree entries that last_changes reads in all
MAX_ROWS = 3000  # diff rows on one page
MAX_DIFF = 20 * 1024 * 1024  # bytes of all changed files of one diff
MAX_LISTED = 1000  # files of one diff that are opened; later ones are only listed

HUNK = re.compile(rb"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)")


class Missing(Exception):
    """No such branch, commit or path."""


At = namedtuple("At", "branch commit")  # branch is None when a hash was given
Entry = namedtuple("Entry", "name path is_folder oid")
File = namedtuple("File", "size lines")
Row = namedtuple("Row", "oid commit column into out past")
FileDiff = namedtuple("FileDiff", "path status added removed rows note")
DiffRow = namedtuple("DiffRow", "kind old new text")


# --- which commit --------------------------------------------------------------


def find(repo, at):
    """The At that `at` names: nothing (HEAD's branch, or the first branch if that one
    doesn't exist), a branch, or else a full hash that a branch reaches."""
    if not at:
        branch, commit = read_head(repo)
        if branch and commit:
            return At(branch, commit)
        for first in branches(repo).items():  # they come in the order of their names
            return At(*first)
    else:
        tip = branches(repo).get(at)  # a dictionary lookup: no path is built from `at`
        if tip:
            return At(at, tip)
        if reaches(repo, at):
            return At(None, at)
    raise Missing(at)


def reaches(repo, oid):
    """Whether a branch reaches commit `oid`. A walk from all tips that stops when it is
    found, so a commit that isn't there costs the whole history."""
    if not re.fullmatch(FULL_HASH, oid) or not (repo / "objects" / oid[:2] / oid[2:]).is_file():
        return False
    return any(found == oid for found, _ in walk(repo, *branches(repo).values()))


# --- trees and files -----------------------------------------------------------


def _tree(repo, oid):
    """{name: (mode, hash)} of one tree. Names are any bytes: nothing is written to disk
    here, so the rules for Windows file names don't apply."""
    kind, data = read_object(repo, oid)
    if kind != "tree":
        raise TgitError(f"{oid} is a {kind}, not a tree")
    return {name: (mode, child) for mode, name, child in parse_tree(data)}


def look(repo, commit, path):
    """The entries of the folder at `path`, or the one Entry of a file. Reads only the trees
    on the way, one per part of the path."""
    parts = path.split(b"/") if path else []
    if any(part in (b"", b".", b"..") for part in parts):
        raise Missing(path)
    mode, oid = FOLDER_MODE, read_commit(repo, commit).tree
    for part in parts:
        found = _tree(repo, oid).get(part) if mode == FOLDER_MODE else None
        if not found:
            raise Missing(path)
        mode, oid = found
    if mode != FOLDER_MODE:
        return Entry(parts[-1], path, False, oid)
    prefix = path + b"/" if path else b""
    entries = [
        Entry(name, prefix + name, kind == FOLDER_MODE, child)
        for name, (kind, child) in _tree(repo, oid).items()
    ]
    return sorted(entries, key=lambda e: (not e.is_folder, e.name))


def last_changes(repo, commit, entries):
    """{path: hash} of the commit that `git log -1 <commit> -- <path>` names, for `entries`
    of one folder as `look` gives them.

    The idea: all paths go back through history together. At a commit, a path that a parent
    has with the same object was not changed here, so it moves to the first such parent; a
    path that no parent has that way was changed here, and that is its answer. This is how
    Git simplifies history for one path, so it also ignores the other sides of a merge.
    A path is at one commit at a time and only moves to older ones, so it is answered once.
    The newest waiting commit goes first, so paths that meet again travel on as one.
    Cost: for at most LOOK_BACK commits, the parents and the names still waiting. Only the
    names asked for are kept, and only of the last few trees: neighbouring commits share
    most of them, so an older one is hardly ever read again. After MAX_READ tree entries the
    search stops, also between the parents of one commit. What isn't answered by then is
    left out rather than guessed.
    """
    if not entries:
        return {}
    folder = entries[0].path.rpartition(b"/")[0]
    parts = folder.split(b"/") if folder else []
    wanted = {entry.name for entry in entries} | set(parts)
    entries_read = 0

    @functools.lru_cache(maxsize=32)
    def tree(oid):
        nonlocal entries_read
        found = _tree(repo, oid)
        entries_read += len(found)
        return {n: e for n, e in found.items() if n in wanted}

    @functools.cache
    def get(oid):
        """(tree, parents, time) of a commit: its message may be long and isn't kept."""
        commit = read_commit(repo, oid)
        return commit.tree, commit.parents, commit.committer.seconds

    def listing(oid):
        """The folder as it is in commit `oid`; empty if it isn't a folder there."""
        found = tree(get(oid)[0])
        for part in parts:
            mode, child = found.get(part, (None, None))
            if mode != FOLDER_MODE:
                return {}
            found = tree(child)
        return found

    result, pending, heap, looked = {}, {}, [], set()

    def wait(oid, names):
        if oid not in pending:
            pending[oid] = set()
            heapq.heappush(heap, (-get(oid)[2], oid))
        pending[oid] |= names

    wait(commit, {entry.name for entry in entries})
    while heap and entries_read < MAX_READ:
        _, oid = heapq.heappop(heap)
        names = pending.pop(oid)
        if oid not in looked:  # skewed clocks can bring a commit back: it counts once
            if len(looked) >= LOOK_BACK:
                continue
            looked.add(oid)
        here = listing(oid)
        for parent in get(oid)[1]:
            if not names:
                break
            if entries_read >= MAX_READ:
                return result  # a parent not looked at may have the rest unchanged
            there = listing(parent)
            same = names if there is here else {n for n in names if there.get(n) == here[n]}
            if same:
                wait(parent, same)
                names = names - same
        for name in names:
            result[folder + b"/" + name if folder else name] = oid
    return result


def blob_size(repo, oid):
    """The size of blob `oid` as its header says, unpacking only the first bytes."""
    if not re.fullmatch(FULL_HASH, oid):  # checked before a path is built from it
        raise TgitError(f"not a valid object name: {oid}")
    stream, head = zlib.decompressobj(), b""
    try:
        with open(repo / "objects" / oid[:2] / oid[2:], "rb") as f:
            while b"\0" not in head and len(head) < 64:
                chunk = stream.unconsumed_tail or f.read(512)
                if not chunk:
                    break
                head += stream.decompress(chunk, 64 - len(head))
    except (OSError, zlib.error) as e:
        raise TgitError(f"missing or corrupt object {oid}") from e
    header = HEADER.match(head)
    if not header or header[1] != b"blob":
        raise TgitError(f"{oid} is not a blob")
    return int(header[2])


def read_file(repo, oid):
    """The size and lines of a blob; no lines if it is too large or binary."""
    size = blob_size(repo, oid)
    if size > MAX_FILE:
        return File(size, None)
    data = read_blob(repo, oid)
    if is_binary(data):
        return File(len(data), None)
    lines = [
        line[:-1].removesuffix(b"\r") if line.endswith(b"\n") else line
        for line in split_lines(data)
    ]
    return File(len(data), lines)


# --- history -------------------------------------------------------------------


def history(repo, tips, skip, count):
    """(rows, more): `count` commits after the first `skip`, as `git log --topo-order`, each
    with the lanes of its row of the graph.

    The idea: a lane is a line going down that waits for one commit. A commit takes over the
    lane that waits for it, or a free one. It hands the lane on to its first parent, and
    every parent that nobody waits for yet gets a lane of its own; a lane nobody needs is
    free again. Since no two lanes wait for the same commit, all lines to a commit meet in
    one place, and no commit comes before all its children, so every line ends further down.
    Cost: the whole history is walked for every page (a child must come first), then
    O(log lanes) per parent up to the end of the page, and O(lanes log lanes) per row shown.
    Rows before the page are computed too, or the lanes would not match across pages.
    """
    ordered = topological(repo, *tips)
    waiting = {}  # commit -> the lane that waits for it
    free, unused = [], itertools.count()

    def take():
        return heapq.heappop(free) if free else next(unused)

    rows = []
    for index, (oid, commit) in enumerate(ordered[: skip + count]):
        lane = waiting.pop(oid, None)
        column = take() if lane is None else lane
        past = sorted(waiting.values()) if index >= skip else None
        parents = commit.parents
        out = set()
        if parents and parents[0] not in waiting:
            waiting[parents[0]] = column
        else:
            heapq.heappush(free, column)
        for parent in parents:
            if parent not in waiting:
                waiting[parent] = take()
            out.add(waiting[parent])
        if index >= skip:
            into = [] if lane is None else [lane]
            rows.append(Row(oid, commit, column, into, sorted(out), past))
    return rows, len(ordered) > skip + count


# --- the changes of a commit ---------------------------------------------------


def _changed_files(repo, old, new):
    """{path: (old hash, new hash)} of the files that differ between two trees; None is a
    missing side. Equal subtrees are not opened. A loop, and both the entries looked at and
    the length of the paths are limited: a small tree can name a huge number of files."""
    trees, files, looked, length = {}, {}, 0, 0
    pending = [(old, new, b"")]
    while pending:
        *pair, prefix = pending.pop()
        for oid in pair:
            if oid and oid not in trees:
                trees[oid] = _tree(repo, oid)
        before, after = (trees[oid] if oid else {} for oid in pair)
        names = before.keys() | after.keys()
        looked += len(names)
        length += len(names) * len(prefix) + sum(map(len, names))
        if looked > 2 * MAX_FILES or length > MAX_PATHS:
            raise TgitError("the trees of these commits are too large to compare")
        for name in names:
            sides = before.get(name), after.get(name)
            if sides[0] == sides[1]:
                continue
            # A name can be a folder on one side and a file on the other: both count.
            below = [s[1] if s and s[0] == FOLDER_MODE else None for s in sides]
            blobs = [s[1] if s and s[0] != FOLDER_MODE else None for s in sides]
            if any(below):
                pending.append((*below, prefix + name + b"/"))
            if any(blobs):
                files[prefix + name] = tuple(blobs)
    return files


def _rows(old, new, limit):
    """The DiffRows of two contents, read from `unified`, which prints as Git does. More
    than `limit` edits are TooDifferent: each edit is a row."""
    rows = []
    for line in unified(old, new, limit).split(b"\n")[:-1]:
        kind = line[:1].decode()
        if kind == "@":  # body lines start with " ", "+", "-" or "\", never with "@"
            header = HUNK.fullmatch(line)
            i, j = int(header[1]), int(header[2])
            rows.append(DiffRow("@", i, j, header[3]))
        elif kind == "\\":
            rows.append(DiffRow(kind, None, None, b"No newline at end of file"))
        else:
            rows.append(DiffRow(kind, i if kind != "+" else None,
                                j if kind != "-" else None, line[1:]))
            i += kind != "+"
            j += kind != "-"
    return rows


def changes(repo, old, new):
    """The changed files from commit `old` (None: nothing) to `new`, in byte order.

    The idea: trees name their content by hash, so comparing them from the root finds the
    changed files without opening what is equal. Only those are read and diffed, one at a
    time, and four limits bound the work: a file over MAX_FILE is skipped by its header
    alone; once the sizes pass MAX_DIFF or the rows pass MAX_ROWS, that file and every
    later one is only listed, and so is every file after the first MAX_LISTED. A file that
    can't fit in the rows left isn't even diffed: it needs at least as many rows as the two
    differ in lines. Right, because the rows are those of `unified`, which gives Git's
    hunks. Cost: the changed trees, plus Myers' diff, O((N + M) * D) for files of N and M
    lines with D edits. The search stops at the rows that are left, so all files of one
    page together make at most about MAX_ROWS edits.
    """
    trees = [None if oid is None else read_commit(repo, oid).tree for oid in (old, new)]
    result, size_used, rows_used, full = [], 0, 0, False
    for path, pair in sorted(_changed_files(repo, *trees).items()):
        status = "added" if not pair[0] else "deleted" if not pair[1] else "changed"
        note, rows = "too large", []
        full = full or len(result) >= MAX_LISTED
        if not full:
            sizes = [blob_size(repo, oid) if oid else 0 for oid in pair]
            if max(sizes) <= MAX_FILE:
                full = size_used + sum(sizes) > MAX_DIFF
                if not full:
                    size_used += sum(sizes)
                    a, b = (read_blob(repo, oid) if oid else b"" for oid in pair)
                    if is_binary(a) or is_binary(b):
                        note = "binary"
                    else:
                        left = MAX_ROWS - rows_used
                        full = abs(a.count(b"\n") - b.count(b"\n")) > left
                        if not full:
                            try:
                                rows = _rows(a, b, left)
                                full = len(rows) > left
                            except TooDifferent:
                                full = True
                        if full:
                            rows = []
                        else:
                            note = None
                            rows_used += len(rows)
        added = removed = None
        if note is None:
            added = sum(row.kind == "+" for row in rows)
            removed = sum(row.kind == "-" for row in rows)
        result.append(FileDiff(path, status, added, removed, rows, note))
    return result
