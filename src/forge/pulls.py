"""Pull requests: what a source branch would do to main.

The invariant: comparing only reads. Its answer depends on the two commits alone, so it
stays right for ever, and it is made outside every lock.
"""

from collections import namedtuple

from forge.web_read import blob_size
from tgit import transfer
from tgit.diff import TooDifferent, is_binary, split_lines
from tgit.diff import compare as compare_lines
from tgit.history import merge_bases, walk
from tgit.merge import merge_files
from tgit.objects import read_blob
from tgit.repo import TgitError
from tgit.worktree import commit_files

# Both are for the files that both sides changed, together, and are read at call time.
MAX_MERGE = 20 * 1024 * 1024  # bytes of their three versions
MAX_CHANGED = 4000  # lines out and in, on both sides: the time of a merge grows with them

# base: the merge base, or None if there is none or more than one
Comparison = namedtuple("Comparison", "merge conflicts ahead behind base")


def compare(repo, main, head):
    """The Comparison of commit `head` with commit `main`.

    A commit that only one of them reaches is one the other lacks: that is ahead and
    behind. Cost: the whole history of both, then the merge itself, without storing it.
    """
    ours = {oid for oid, _ in walk(repo, main)}
    theirs = {oid for oid, _ in walk(repo, head)}
    bases = merge_bases(repo, main, head)
    base = bases[0] if len(bases) == 1 else None
    merge, conflicts = "impossible", []
    if head in ours:
        merge = "nothing"
    elif base:
        merged = merge_snapshots(repo, base, main, head)
        if merged:
            conflicts = [path.decode("utf-8") for path in sorted(merged.conflicts)]
            merge = "conflicts" if conflicts else "clean"
    return Comparison(merge, conflicts, len(theirs - ours), len(ours - theirs), base)


def merge_snapshots(repo, *commits):
    """tgit's Merged of the commits (base, main, head), or None if tgit can't merge them.

    A push lets in names that Windows can't hold, and any size: that is no fault of the
    server, so the answer is None. A damaged object is one, so it stays a TgitError.
    """
    try:
        sides = [commit_files(repo, oid) for oid in commits]
    except (TgitError, UnicodeDecodeError):
        transfer.reachable(repo, commits)  # raises if the reason is damage
        return None
    both = _changed_by_both(*sides)
    if sum(blob_size(repo, oid) for stages in both for oid in stages if oid) > MAX_MERGE:
        return None
    if _too_different(repo, both):
        return None
    try:
        return merge_files(repo, *sides, b"main", b"source")
    except TgitError:  # every blob it needs was read just now, so it is about the names
        return None


def _changed_by_both(base, main, head):
    """The (base, main, head) hashes of each file whose lines `merge_files` will merge."""
    return [
        (base.get(path), ours, head[path]) for path, ours in main.items()
        if path in head and len({base.get(path), ours, head[path]}) == 3
    ]


def _too_different(repo, both):
    """Whether these files together have more than MAX_CHANGED changed lines.

    Without this, a file of 28 kB with many repeated lines keeps the server busy for 39
    seconds, and a larger one far longer. A search that has gone on for too long gives up.
    """
    left = MAX_CHANGED
    for stages in both:
        contents = [read_blob(repo, oid) if oid else b"" for oid in stages]
        if any(map(is_binary, contents)):
            continue  # a conflict, without looking at lines
        base, *sides = map(split_lines, contents)
        for side in sides:
            try:
                left -= sum(mark != b" " for mark, _ in compare_lines(base, side, left))
            except TooDifferent:
                return True
            if left < 0:
                return True
    return False
