"""The three-way merge of two sets of changes to a common base, as Git makes it.

The base is the referee. Comparing it with each side tells who changed which stretch. A
stretch that only one side changed is taken from that side; if both made the same change,
it is taken once. Where they changed the same or touching lines differently, neither is
right by itself: both versions are written between markers and a person decides.
Nothing here writes to the repository or the working folder.
"""

from collections import namedtuple

from tgit.diff import compare, is_binary, split_lines
from tgit.index import check_paths
from tgit.objects import hash_object, read_blob

# A stretch that differs from the base: lines [ours_start:ours_end] of ours stand where
# theirs has [theirs_start:theirs_end]. `kind` says whose lines to take.
Region = namedtuple("Region", "kind ours_start ours_end theirs_start theirs_end")
OURS, THEIRS, CONFLICT, SAME = "ours", "theirs", "conflict", "same"
JOIN_GAP = 3  # two conflicts with this many lines or fewer between them become one

Merged = namedtuple("Merged", "files blobs conflicts opened")


# --- the lines of one file -----------------------------------------------------


def merge_lines(base, ours, theirs, our_name, their_name):
    """Return (data, conflict): `ours` with their changes, and whether markers were needed."""
    base, ours, theirs = split_lines(base), split_lines(ours), split_lines(theirs)
    regions = _join(_refine(_regions(base, ours, theirs), ours, theirs))
    data = _print(regions, base, ours, theirs, our_name, their_name)
    return data, any(region.kind == CONFLICT for region in regions)


def _changes(old, new):
    """The runs of changed lines, as [(start, end, new_start, new_end)]: old[start:end]
    became new[new_start:new_end]. At least one unchanged line separates two of them."""
    changes = []
    i = j = 0
    inside = False
    for mark, _ in compare(old, new):
        if mark == b" ":
            i, j, inside = i + 1, j + 1, False
            continue
        if not inside:
            changes.append((i, i, j, j))
            inside = True
        start, end, new_start, new_end = changes[-1]
        if mark == b"-":
            i += 1
            changes[-1] = start, i, new_start, new_end
        else:
            j += 1
            changes[-1] = start, end, new_start, j
    return changes


def _regions(base, ours, theirs):
    """The stretches that either side changed, in order.

    Changes of the two sides that overlap or touch in the base make one region. Outside the
    regions all three have the same lines, so a position in a side is the position in the
    base plus what that side's earlier changes added or removed.
    """
    changes = sorted(
        [(*change, OURS) for change in _changes(base, ours)]
        + [(*change, THEIRS) for change in _changes(base, theirs)]
    )
    groups = []  # [start in base, end in base, changes]
    for change in changes:
        start, end = change[:2]
        if groups and start <= groups[-1][1]:
            groups[-1][1] = max(groups[-1][1], end)
            groups[-1][2].append(change)
        else:
            groups.append([start, end, [change]])

    regions = []
    shift = {OURS: 0, THEIRS: 0}  # position in that side minus position in the base
    for start, end, group in groups:
        before = dict(shift)
        for _, base_end, _, side_end, side in group:
            shift[side] = side_end - base_end
        region = Region(
            CONFLICT,
            start + before[OURS],
            end + shift[OURS],
            start + before[THEIRS],
            end + shift[THEIRS],
        )
        sides = {change[-1] for change in group}
        if len(sides) == 1:
            region = region._replace(kind=sides.pop())
        elif (
            len(group) == 2
            and group[0][:2] == group[1][:2]
            and ours[region.ours_start : region.ours_end]
            == theirs[region.theirs_start : region.theirs_end]
        ):
            continue  # both made the same change: ours has it already
        regions.append(region)
    return regions


def _refine(regions, ours, theirs):
    """Narrow each conflict to the lines in which its two sides differ from each other."""
    refined = []
    for region in regions:
        kind, i, i_end, j, j_end = region
        if kind != CONFLICT or i == i_end or j == j_end:
            refined.append(region)
            continue
        differences = _changes(ours[i:i_end], theirs[j:j_end])
        if not differences:  # ours is right as it is; the region still keeps neighbours apart
            refined.append(region._replace(kind=SAME))
        refined += [Region(CONFLICT, i + a, i + b, j + c, j + d) for a, b, c, d in differences]
    return refined


def _join(regions):
    """Join neighbouring conflicts with at most JOIN_GAP lines between them."""
    joined = []
    for region in regions:
        last = joined[-1] if joined else None
        if (
            last
            and last.kind == region.kind == CONFLICT
            and region.ours_start - last.ours_end <= JOIN_GAP
        ):
            joined[-1] = last._replace(ours_end=region.ours_end, theirs_end=region.theirs_end)
        else:
            joined.append(region)
    return joined


def _crlf(lines, at):
    """Does line `at` end in CRLF? A last line with no ending is judged by the one before
    it. None if there is nothing to judge by."""
    if not lines:
        return None
    if not lines[at].endswith(b"\n"):
        if at == 0:
            return None
        at -= 1
    return lines[at].endswith(b"\r\n")


def _marker_end(region, base, ours, theirs):
    """CRLF only if the line before the conflict on both sides (or the first line) allows
    it and the first line of the base has it."""
    crlf = (
        _crlf(ours, max(region.ours_start - 1, 0)) is not False
        and _crlf(theirs, max(region.theirs_start - 1, 0)) is not False
        and _crlf(base, 0) is True
    )
    return b"\r\n" if crlf else b"\n"


def _ended(lines, newline):
    """The lines, the last one given a newline if it has none, so a marker can follow."""
    if lines and not lines[-1].endswith(b"\n"):
        return [*lines[:-1], lines[-1] + newline]
    return lines


def _print(regions, base, ours, theirs, our_name, their_name):
    """Ours, with each region replaced by what its kind asks for."""
    out = []
    at = 0  # the lines of ours before this are written
    for region in regions:
        kind, i, i_end, j, j_end = region
        if kind == SAME:
            continue
        out += ours[at:i]
        if kind == OURS:
            out += ours[i:i_end]
        elif kind == THEIRS:
            out += theirs[j:j_end]
        else:
            newline = _marker_end(region, base, ours, theirs)
            out += [b"<<<<<<< " + our_name + newline, *_ended(ours[i:i_end], newline)]
            out += [b"=======" + newline, *_ended(theirs[j:j_end], newline)]
            out += [b">>>>>>> " + their_name + newline]
        at = i_end
    return b"".join(out + ours[at:])


# --- whole snapshots -----------------------------------------------------------


def merge_files(repo, base, ours, theirs, our_name, their_name):
    """Merge three snapshots {path: blob hash}. Reads only the files that both sides
    changed differently, and writes nothing.

    `files` is what the working folder should hold, `blobs` the contents made here,
    `conflicts` {path: (base, ours, theirs) hashes, None where absent} and `opened` the
    paths whose content was merged. Renames are not followed. TgitError if the files can't
    all be in one Windows folder.
    """
    files, conflicts, both_changed = {}, {}, []
    for path in sorted({*base, *ours, *theirs}):
        stages = old, our, their = base.get(path), ours.get(path), theirs.get(path)
        if our == their or their == old:
            result = our
        elif our == old:
            result = their
        elif our is None or their is None:  # one side deleted it, the other changed it
            result = our or their
            conflicts[path] = stages
        else:
            result = our
            both_changed.append((path, stages))
        if result:
            files[path] = result
    check_paths(files)  # merging contents adds and removes no path

    blobs = {}
    for path, stages in both_changed:
        contents = [read_blob(repo, oid) if oid else b"" for oid in stages]
        if any(map(is_binary, contents)):
            conflicts[path] = stages  # ours stays
            continue
        data, conflict = merge_lines(*contents, our_name, their_name)
        oid = hash_object("blob", data)
        files[path] = oid
        if oid not in stages:
            blobs[oid] = data
        if conflict:
            conflicts[path] = stages
    return Merged(files, blobs, conflicts, [path for path, _ in both_changed])
