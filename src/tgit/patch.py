"""The text of `tgit diff`, and the summary Git prints under `commit`.

Both compare two snapshots, each a {path: blob hash}. A path whose hash is the same on
both sides is unchanged, so only the others are compared line by line. Nothing here writes:
a file of the working folder is hashed and kept in memory, never stored. A conflicted path
of the index has no single content, so it gets one "Unmerged path" line instead.
"""

from tgit.diff import compare, is_binary, split_lines, unified
from tgit.history import read_commit
from tgit.index import quote, read_stages
from tgit.objects import hash_object, read_blob
from tgit.refs import read_head, resolve, short_hash
from tgit.repo import TgitError
from tgit.worktree import commit_files, scan

NO_HASH = "0000000"  # stands for the missing side of a new or deleted file


# --- the two sides -------------------------------------------------------------


def _index_files(repo):
    """({path: blob hash}, the conflicted paths) of the index."""
    entries, conflicts = read_stages(repo)
    return {path: entry.oid for path, entry in entries.items()}, conflicts.keys()


def unstaged_patch(repo):
    """Index against folder, for tracked paths only; the folder is listed as `status` does.

    Each file is read once, so the printed hash and lines are of the same content.
    """
    index, unmerged = _index_files(repo)
    disk = scan(repo, index.keys() | unmerged)
    folder, unstored = {}, {}
    for path, oid in index.items():
        if path in disk:
            data = disk[path].read_bytes()
            folder[path] = hash_object("blob", data)
            if folder[path] != oid:
                unstored[folder[path]] = data
    return _patch(repo, index, folder, unstored, unmerged)


def staged_patch(repo):
    """HEAD against index; before the first commit, HEAD has no files."""
    index, unmerged = _index_files(repo)
    return _patch(repo, commit_files(repo, read_head(repo)[1]), index, {}, unmerged)


def commits_patch(repo, old, new):
    """One commit against another, each named as `resolve` allows."""
    old, new = resolve(repo, old), resolve(repo, new)
    return _patch(repo, commit_files(repo, old), commit_files(repo, new), {})


# --- the patch -----------------------------------------------------------------


def _changed_paths(old, new):
    """The paths that differ, in byte order. No renames: that is one path gone, one new."""
    return sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))


def _content(repo, oid, unstored):
    """The bytes of blob `oid`, from `unstored` or the store; b"" for a missing side."""
    if oid is None:
        return b""
    if oid in unstored:
        return unstored[oid]
    return read_blob(repo, oid)


def _patch(repo, old, new, unstored, unmerged=frozenset()):
    """The whole patch, built before any of it is printed: a bad blob leaves no half."""
    return b"".join(
        b"* Unmerged path %s\n" % path
        if path in unmerged
        else _file_patch(repo, path, old.get(path), new.get(path), unstored)
        for path in sorted({*_changed_paths(old, new), *unmerged})
    )


def _file_patch(repo, path, old_oid, new_oid, unstored):
    """Git's header lines for one file, then its hunks; an oid is None for a missing side."""
    old_name, new_name = quote(b"a/" + path), quote(b"b/" + path)
    out = [b"diff --git %s %s\n" % (old_name, new_name)]
    if old_oid is None:
        out.append(b"new file mode 100644\n")
    elif new_oid is None:
        out.append(b"deleted file mode 100644\n")
    old_hash, new_hash = (
        short_hash(repo, oid) if oid else NO_HASH for oid in (old_oid, new_oid)
    )
    mode = " 100644" if old_oid and new_oid else ""
    out.append(f"index {old_hash}..{new_hash}{mode}\n".encode())

    old = _content(repo, old_oid, unstored)
    new = _content(repo, new_oid, unstored)
    if old == new:  # an empty file appeared or went: there are no lines to show
        return b"".join(out)
    if old_oid is None:
        old_name = b"/dev/null"
    if new_oid is None:
        new_name = b"/dev/null"
    if is_binary(old) or is_binary(new):
        out.append(b"Binary files %s and %s differ\n" % (old_name, new_name))
    else:
        for mark, name in ((b"---", old_name), (b"+++", new_name)):
            # A TAB ends a name with a space in it, so that a reader sees where it stops.
            tab = b"\t" if b" " in path and name != b"/dev/null" else b""
            out.append(b"%s %s%s\n" % (mark, name, tab))
        out.append(unified(old, new))
    return b"".join(out)


# --- the summary under `commit` ------------------------------------------------


def _count(number, word):
    return f"{number} {word}{'' if number == 1 else 's'}"


def commit_summary(repo, parent, oid):
    """The lines under `[branch hash] subject` for commit `oid` on top of `parent` (None for
    a root commit). Read from the two commits, so it describes exactly what was committed.
    """
    commit = read_commit(repo, oid)
    author = b""
    if commit.author.name != commit.committer.name:  # "Name <email>", the date aside
        author = f" Author: {commit.author.name}\n".encode("utf-8")
    return author + change_summary(repo, commit_files(repo, parent), commit_files(repo, oid))


def change_summary(repo, old, new):
    """The counts and the created and deleted files between two snapshots, as `commit` and
    `merge` print them; nothing if the snapshots are equal."""
    paths = _changed_paths(old, new)
    insertions = deletions = 0
    modes = []
    for path in paths:
        before = _content(repo, old.get(path), {})
        after = _content(repo, new.get(path), {})
        if path not in old:
            modes.append(b" create mode 100644 %s\n" % quote(path))
        elif path not in new:
            modes.append(b" delete mode 100644 %s\n" % quote(path))
        if not (is_binary(before) or is_binary(after)):  # binary files have no lines
            marks = [mark for mark, _ in compare(split_lines(before), split_lines(after))]
            insertions += marks.count(b"+")
            deletions += marks.count(b"-")

    if not paths:
        return b""
    totals = [f"{_count(len(paths), 'file')} changed"]
    # A zero is left out, unless both are zero.
    if insertions or not deletions:
        totals.append(f"{_count(insertions, 'insertion')}(+)")
    if deletions or not insertions:
        totals.append(f"{_count(deletions, 'deletion')}(-)")
    return b"".join([f" {', '.join(totals)}\n".encode(), *modes])
