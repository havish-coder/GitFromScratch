"""The diff of two files: the fewest deleted and inserted lines, printed as Git's hunks.
(With more than MAX_EDITS of them the search is done in parts: still right, but no longer
sure to be the fewest.)

The method is Myers' (1986). Picture a grid: x counts lines of the old file already used,
y lines of the new one. A step right deletes a line, a step down inserts one, and a
diagonal step keeps a line that both files have. Only right and down cost an edit, so the
shortest edit script is the cheapest path from (0, 0) to (len(old), len(new)).
Pure functions: nothing here knows about a repository.
"""

import re
from array import array

CONTEXT = 3  # unchanged lines shown around a change
MAX_EDITS = 4000  # searched in one go: at most a few seconds and about 35 MB
BINARY_WINDOW = 8000  # as Git: a NUL byte among the first 8000 makes a file binary


def split_lines(data):
    """The lines of `data`, each keeping its "\\n" (only the last one may lack it).

    Not bytes.splitlines(), which would also end a line at a lone "\\r".
    """
    *whole, rest = data.split(b"\n")
    return [line + b"\n" for line in whole] + ([rest] if rest else [])


class TooDifferent(Exception):
    """The two texts differ in more places than the caller allows."""


class Work:
    """How many diagonals searches may still look at. Its time grows with the square of the
    edits, so this, not a limit on edits, bounds the time. `left` never goes below 0.
    """

    def __init__(self, steps):
        self.left = steps


def is_binary(data):
    return b"\0" in data[:BINARY_WINDOW]


# --- the edit script -----------------------------------------------------------


def compare(old, new, limit=None, work=None):
    """The shortest edit script as [(mark, line)], mark b" ", b"-" or b"+" (see _kept for
    very different files).

    Within one change, all "-" lines come before all "+" lines. With a `limit`, TooDifferent
    is raised once the search has made more edits than that. With a `work` (a Work, which
    several compares may share), it is raised before the search looks at more diagonals
    than are left: that bounds its time.
    """
    deleted, inserted = _changed(old, new, limit, work)
    # In this order, as Git: the old file beside the new one as searched, then the new file
    # beside the finished old one.
    deleted = _slide(old, deleted, inserted)
    inserted = _slide(new, inserted, deleted)
    script = []
    i = j = 0
    while i < len(old) or j < len(new):
        if i < len(old) and deleted[i]:
            script.append((b"-", old[i]))
            i += 1
        elif j < len(new) and inserted[j]:
            script.append((b"+", new[j]))
            j += 1
        else:  # neither line is changed, so the two are equal
            script.append((b" ", old[i]))
            i += 1
            j += 1
    return script


def _changed(old, new, limit, work):
    """Two lists of flags: is line i of old deleted, is line j of new inserted?

    Before the search, what needs no searching is taken away. None of it can make the
    script longer than the shortest one.
    """
    # Equal lines at the start and at the end are kept.
    shorter = min(len(old), len(new))
    start = 0
    while start < shorter and old[start] == new[start]:
        start += 1
    end = 0
    while end < shorter - start and old[-1 - end] == new[-1 - end]:
        end += 1
    # One small number per distinct line: numbers compare faster than lines.
    numbers = {}
    a = [numbers.setdefault(line, len(numbers)) for line in old[start : len(old) - end]]
    b = [numbers.setdefault(line, len(numbers)) for line in new[start : len(new) - end]]
    # A line that only one side has can't be kept, so it is changed whatever the search says.
    both = set(a) & set(b)
    from_a = [i for i, number in enumerate(a) if number in both]
    from_b = [j for j, number in enumerate(b) if number in both]

    # Every line between the common start and end is changed, unless the search keeps it.
    deleted = [start <= i < len(old) - end for i in range(len(old))]
    inserted = [start <= j < len(new) - end for j in range(len(new))]
    for x, y in _kept([a[i] for i in from_a], [b[j] for j in from_b], limit, work):
        deleted[start + from_a[x]] = inserted[start + from_b[y]] = False
    return deleted, inserted


def _kept(a, b, limit, work):
    """The pairs (x, y), a[x] == b[y], that the script keeps.

    One search is enough for up to MAX_EDITS edits. After that, what it found is taken and
    a new search starts from there. Each part is the shortest, the whole often nearly so;
    it can be many times longer if a block of more than MAX_EDITS lines has moved.
    """
    pairs = []
    budget = () if work is None else (work,)  # without one, _search(a, b) as ever
    x = y = edits = 0
    while x < len(a) and y < len(b):
        steps, more_x, more_y = _search(a[x:], b[y:], *budget)
        edits += len(steps)
        if limit is not None and edits > limit:
            raise TooDifferent
        pairs += [(x + i, y + j) for i, j in _walk_back(steps, more_x, more_y)]
        x, y = x + more_x, y + more_y
    return pairs


def _search(a, b, work=None):
    """Look for the path to the corner (len(a), len(b)) with the fewest edits.

    Returns (steps, x, y): (x, y) is where it ends, and item d of `steps` says how far
    paths with d edits get, for every d below the answer.

    Diagonal k holds the points with x - y = k. The furthest-reaching point on it after d
    edits is the one with the largest x. It is all we need to remember, since whatever can
    be done from a point further back can be done from there too. Each edit moves k by one,
    so d edits end on -d, -d+2, ..., d: every second diagonal. The d are tried in order
    0, 1, 2, ..., so the first path to reach the corner has the fewest edits.

    O((len(a) + len(b)) * d) time and O(d * d) memory for an answer of d edits. If it takes
    more than MAX_EDITS, (x, y) is the point nearest to the corner so far.

    With a `work`, each round first takes its number of diagonals from it, or raises
    TooDifferent if not that many are left.
    """
    n, m = len(a), len(b)
    far = {1: 0}  # far[k] is that x; this entry makes the path with 0 edits start at x = 0
    steps = []
    for d in range(MAX_EDITS + 1):
        # From -d to d, without the finished diagonals. Deleting all of a and inserting i
        # lines takes n + i edits and ends at the right edge on diagonal n - i, so after
        # that round nothing further can be found there (at the bottom, the same with b).
        low = -d + 2 * max(0, d - m)
        high = d - 2 * max(0, d - n)
        if work is not None:
            diagonals = (high - low) // 2 + 1
            if diagonals > work.left:
                raise TooDifferent
            work.left -= diagonals
        for k in range(low, high + 1, 2):
            if k == -d or (k != d and far[k - 1] < far[k + 1]):
                x = far[k + 1]  # from the diagonal above: insert a line of b
            else:
                x = far[k - 1] + 1  # from the diagonal below: delete a line of a
            y = x - k
            while x < n and y < m and a[x] == b[y]:  # equal lines are free
                x += 1
                y += 1
            far[k] = x
            if x >= n and y >= m:
                return steps, n, m
        # Only the diagonals just written, as 4-byte numbers.
        steps.append((low, array("i", [far[k] for k in range(low, high + 1, 2)])))
    # Too many edits. The last round gave the possible ends (one may lie a step outside the
    # grid); the rounds before it lead back from there, so the last one is left out.
    ends = [(far[k], far[k] - k) for k in range(low, high + 1, 2)]
    x, y = max((end for end in ends if end[0] <= n and end[1] <= m), key=sum)
    return steps[:-1], x, y


def _x_on(step, k):
    """The furthest x on diagonal k in one item of `steps`, which has every second one."""
    low, row = step
    return row[(k - low) // 2]


def _walk_back(steps, x, y):
    """The pairs of equal lines on the path that `_search` found to (x, y).

    From the end, one edit at a time, making the same choice as the search did.
    """
    pairs = []
    for d in range(len(steps), 0, -1):
        step = steps[d - 1]  # where the paths with d - 1 edits ended
        k = x - y
        if k == -d or (k != d and _x_on(step, k - 1) < _x_on(step, k + 1)):
            k += 1  # edit d was an insertion: x stayed
            before = after = _x_on(step, k)
        else:
            k -= 1  # edit d was a deletion: x grew by one
            before = _x_on(step, k)
            after = before + 1
        while x > after:  # the equal lines that followed the edit
            x, y = x - 1, y - 1
            pairs.append((x, y))
        x, y = before, before - k
    return pairs + [(i, i) for i in range(x)]  # equal lines before the first edit


def _slide(lines, changed, other):
    """The flags with each run of changed lines where Git shows it. The script gets no
    longer and no shorter.

    A run may move up by one when the line above it equals its last line, and down when its
    first line equals the line below: keeping the one or the other leaves the same text. A
    run that reaches another one joins it. From first to last, each run is moved as far up
    as it goes, then as far down (again if it has grown), and then back up to the lowest
    place where it lies beside a run of `other`, the other file's flags, if it passed one.
    """
    # Runs of the two files lie beside each other if as many unchanged lines are before them.
    beside, unchanged = set(), 0
    for flag in other:
        if flag:
            beside.add(unchanged)
        else:
            unchanged += 1

    changed = list(changed)
    end = kept = 0  # `kept` counts the unchanged lines before the current run
    while end < len(lines):
        if not changed[end]:
            end, kept = end + 1, kept + 1
            continue
        first = end  # changed[first:end] is the run being moved
        while end < len(lines) and changed[end]:
            end += 1
        size = 0
        while size != end - first:
            size = end - first
            while first > 0 and lines[first - 1] == lines[end - 1]:  # up
                first, end, kept = first - 1, end - 1, kept - 1
                changed[first], changed[end] = True, False
                while first > 0 and changed[first - 1]:
                    first -= 1
            match = end if kept in beside else None  # its end when last beside a run
            while end < len(lines) and lines[first] == lines[end]:  # down
                changed[first], changed[end] = False, True
                first, end, kept = first + 1, end + 1, kept + 1
                while end < len(lines) and changed[end]:
                    end += 1
                if kept in beside:
                    match = end
        while match is not None and end > match:  # back: these moves were just made
            first, end, kept = first - 1, end - 1, kept - 1
            changed[first], changed[end] = True, False
    return changed


# --- hunks ---------------------------------------------------------------------


def unified(old, new, limit=None):
    """The hunks of `git diff` that turn `old` into `new`; b"" if they are equal. `limit` is
    for `compare`."""
    old_lines = split_lines(old)
    script = compare(old_lines, split_lines(new), limit)
    out = []
    at = i = j = 0  # script[at] comes after i lines of old and j lines of new
    searched, heading = 0, b""  # no line of old below `searched` has been looked at
    for start, end in _hunks(script):
        i, j = i + start - at, j + start - at  # only unchanged lines between hunks
        for line in reversed(old_lines[searched:i]):
            text = _function_text(line)
            if text:
                heading = b" " + text
                break
        searched = i  # if nothing matched, the earlier hunk's heading is still the nearest
        body = script[start:end]
        old_count = sum(mark != b"+" for mark, _ in body)
        new_count = sum(mark != b"-" for mark, _ in body)
        out.append(b"@@ -%s +%s @@%s\n" % (_range(i, old_count), _range(j, new_count), heading))
        for mark, line in body:
            out += [mark, line]
            if not line.endswith(b"\n"):
                out.append(b"\n\\ No newline at end of file\n")
        at, i, j = end, i + old_count, j + new_count
    return b"".join(out)


def _hunks(script):
    """[start, end] slices of the script: every change with its context. Slices that
    overlap or touch are one, so up to 2 * CONTEXT unchanged lines don't split a hunk."""
    hunks = []
    for at, (mark, _) in enumerate(script):
        if mark == b" ":
            continue
        start, end = max(0, at - CONTEXT), min(len(script), at + CONTEXT + 1)
        if hunks and start <= hunks[-1][1]:
            hunks[-1][1] = end
        else:
            hunks.append([start, end])
    return hunks


def _range(before, count):
    """"first,count" of a hunk header, `before` being the number of lines above the hunk.
    A count of 1 is left out, and an empty range names the line it comes after."""
    first = before + 1 if count else before
    return b"%d" % first if count == 1 else b"%d,%d" % (first, count)


def _function_text(line):
    """What Git shows after "@@" if `line` is the nearest one above that starts like a
    name, else None: at most 80 bytes, cut again before anything that isn't UTF-8."""
    if not re.match(rb"[A-Za-z_$]", line):
        return None
    text = line[:80].rstrip(b" \t\r\n")
    try:
        valid = text.decode("utf-8")
    except UnicodeDecodeError as e:
        valid = text[: e.start].decode("utf-8")
    return re.split("[\ufffe\uffff]", valid)[0].encode("utf-8")  # Git rejects these two too
