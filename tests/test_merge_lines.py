"""M4 piece 2: merging the lines of one file (`tgit.merge.merge_lines`).

The oracle is `git merge-tree` with the Myers diff, the same level of conflict joining as
`git merge` (NOT `git merge-file`, which joins more). Hundreds of files go into one call: a
repository built by one `fast-import`, with a branch for each of base, ours and theirs.
The Git helpers here are also used by test_merge_files.py.
"""

import importlib
import itertools
import random

import pytest

from conftest import run_git
from tgit.diff import compare, split_lines


def tgit_merge():
    """Imported inside each test, so a missing module fails tests, not collection."""
    return importlib.import_module("tgit.merge")


# --- the Git oracle, also used by test_merge_files.py -----------------------------------


def fast_import(root, branches):
    """[(branch, parent or None, {path bytes: content})]: one commit each, in one process."""
    out, mark = [], 0
    for branch, parent, files in branches:
        marks = {}
        for path, data in files.items():
            mark += 1
            marks[path] = mark
            out.append(b"blob\nmark :%d\ndata %d\n%s\n" % (mark, len(data), data))
        out.append(b"commit refs/heads/%s\n" % branch.encode())
        out.append(b"committer A <a@x> 1700000000 +0000\ndata 1\nm\n")
        if parent:
            out.append(b"from refs/heads/%s\n" % parent.encode())
        out.append(b"deleteall\n")
        out += [b"M 100644 :%d %s\n" % (number, path) for path, number in marks.items()]
        out.append(b"\n")
    run_git(
        "-c", "fastimport.unpackLimit=1", "fast-import", "--quiet", "--force",
        cwd=root, input=b"".join(out),
    )  # fmt: skip


def git_merge(root, base, ours, theirs, guess=None):
    """Merge three {path: content} snapshots with real Git. Renames are off, the diff Myers.

    Returns (files, stages, merged_paths): files is {path: blob hash} of the result tree,
    stages {path: (base, ours, theirs)} of the conflicted paths (None for a missing one), and
    merged_paths the sorted paths Git said "Auto-merging" about. `guess` is a snapshot put in
    the store beforehand, so that Git needn't write results that are already there.
    """
    run_git("init", "-q", "--bare", cwd=root)
    branches = [("base", None, base), ("ours", "base", ours), ("theirs", "base", theirs)]
    if guess is not None:
        branches.append(("guess", None, guess))
    fast_import(root, branches)
    result = run_git(
        "-c", "merge.conflictStyle=merge", "merge-tree", "--write-tree", "-z", "--messages",
        "-X", "no-renames", "-X", "diff-algorithm=myers", "ours", "theirs",
        cwd=root, check=False,
    )  # fmt: skip
    assert result.returncode in (0, 1), result.stderr
    # tree, the conflicted stages, an empty field, then [count, paths..., kind, message]
    fields = result.stdout.split(b"\0")
    tree = fields.pop(0).decode()
    stages, at = {}, 0
    while at < len(fields) and fields[at]:
        head, path = fields[at].split(b"\t", 1)
        _mode, oid, stage = head.split()
        stages.setdefault(path, [None, None, None])[int(stage) - 1] = oid.decode()
        at += 1
    at += 1
    merged_paths = []
    while at < len(fields) and fields[at]:
        count = int(fields[at])
        paths, kind = fields[at + 1 : at + 1 + count], fields[at + 1 + count]
        if kind == b"Auto-merging":
            merged_paths += paths
        at += count + 3
    files = {}
    listing = run_git("ls-tree", "-r", "-z", "--full-tree", tree, cwd=root)
    for entry in listing.split(b"\0")[:-1]:
        head, path = entry.split(b"\t", 1)
        files[path] = head.split()[2].decode()
    return files, {p: tuple(s) for p, s in stages.items()}, sorted(merged_paths)


def read_blobs(root, ids):
    """{hash: content}, from one `cat-file --batch`."""
    ids = sorted(set(ids))
    out = run_git("cat-file", "--batch", cwd=root, input="".join(i + "\n" for i in ids).encode())
    found, at = {}, 0
    for oid in ids:
        end = out.index(b"\n", at)
        size = int(out[at:end].split()[2])
        found[oid] = out[end + 1 : end + 1 + size]
        at = end + size + 2
    return found


def git_merge_lines(root, cases, guess=None):
    """[(base, ours, theirs)] -> [(merged bytes, conflict)] from one merge. A base of None is
    an add/add. The marker labels are b"ours" and b"theirs"."""
    names = [b"f%05d" % i for i in range(len(cases))]
    sides = [{n: c[k] for n, c in zip(names, cases) if c[k] is not None} for k in range(3)]
    files, stages, _ = git_merge(root, *sides, guess=guess and dict(zip(names, guess)))
    blobs = read_blobs(root, files.values())
    return [(blobs[files[name]], name in stages) for name in names]


def ours_merged(base, ours, theirs):
    data, conflict = tgit_merge().merge_lines(base or b"", ours, theirs, b"ours", b"theirs")
    return data, conflict


# --- the fixed cases ---------------------------------------------------------------------


def text(words):
    """b"a b c" -> b"a\\nb\\nc\\n": one line for each word."""
    return b"".join(word + b"\n" for word in words.split())


def expected(shape):
    """The report's notation: "|" ends a line; <<< === >>> are the marker lines."""
    return (
        shape.replace(b"|", b"\n")
        .replace(b"<<<", b"<<<<<<< ours")
        .replace(b">>>", b">>>>>>> theirs")
        .replace(b"===", b"=======")
    )


# name: (base, ours, theirs, result): observed with merge-tree, see the hand check below.
WORKED = {
    "01-separate-lines": (b"a b c", b"A b c", b"a b C", b"A|b|C|"),
    "02-touching-lines": (b"a b", b"A b", b"a B", b"<<<|A|b|===|a|B|>>>|"),
    "03-two-inserts-one-place": (b"a b", b"a X b", b"a Y b", b"a|<<<|X|===|Y|>>>|b|"),
    "04-same-insert": (b"a b", b"a X b", b"a X b", b"a|X|b|"),
    "05-one-insert-longer": (b"a b", b"a X b", b"a X Y b", b"a|X|<<<|===|Y|>>>|b|"),
    "06-delete-next-to-insert": (b"a b c", b"a c", b"a b Y c", b"a|<<<|===|b|Y|>>>|c|"),
    "07-partly-the-same": (b"a b c d", b"a X Y d", b"a X Z d", b"a|X|<<<|Y|===|Z|>>>|d|"),
    "08-same-line-other-range": (b"a b c d", b"a X c d", b"a X d", b"a|X|<<<|c|===|>>>|d|"),
    "09-identical-plus-one-more": (b"a b c", b"X b c", b"X b Z", b"X|b|Z|"),
    "10-five-braces-between": (
        b"a b c d e f g",
        b"1 } } } } } 2",
        b"3 } } } } } 4",
        b"<<<|1|===|3|>>>|}|}|}|}|}|<<<|2|===|4|>>>|",
    ),
    "11-gap-of-3-is-joined": (
        b"a b c d e",
        b"1 p q r 2",
        b"3 p q r 4",
        b"<<<|1|p|q|r|2|===|3|p|q|r|4|>>>|",
    ),
    "12-gap-of-4-is-not": (
        b"a b c d e f",
        b"1 p q r s 2",
        b"3 p q r s 4",
        b"<<<|1|===|3|>>>|p|q|r|s|<<<|2|===|4|>>>|",
    ),
    "12b-a-clean-change-keeps-them-apart": (
        b"a b c d e",
        b"A b C d E",
        b"X b c d Y",
        b"<<<|A|===|X|>>>|b|C|d|<<<|E|===|Y|>>>|",
    ),
    "13-one-change-touches-two": (
        b"a b c d e",
        b"A b C d e",
        b"a Q d e",
        b"<<<|A|b|C|===|a|Q|>>>|d|e|",
    ),
    "14-all-deleted": (b"a b", b"A b", b"", b"<<<|A|b|===|>>>|"),
    "15-a-change-slid-back": (b"b b b", b"{ b", b"b b b b", b"{|b|b|"),
}
WORKED = {
    name: (text(b), text(o), text(t), expected(result))
    for name, (b, o, t, result) in WORKED.items()
}


def other_cases():
    """Cases without a hand-written result: Git says what comes out."""
    abc = text(b"a b c")
    cases = {
        "all-empty": (b"", b"", b""),
        "empty-base-same": (b"", abc, abc),
        "empty-base-different": (b"", abc, text(b"a X c")),
        "empty-base-ours-empty": (b"", b"", abc),
        "empty-ours": (abc, b"", text(b"a X c")),
        "empty-theirs": (abc, text(b"a X c"), b""),
        "both-delete-everything": (abc, b"", b""),
        "delete-everything-one-side": (abc, b"", abc),
        "only-ours-changed": (abc, text(b"a X c"), abc),
        "only-theirs-changed": (abc, abc, text(b"a X c")),
        "nothing-changed": (abc, abc, abc),
        "both-the-same-change": (abc, text(b"a X c"), text(b"a X c")),
        "newline-removed-against-a-change": (b"a\nb\nc\n", b"a\nb\nc", b"a\nb\nC\n"),
        "y-against-y-newline": (b"x\n", b"y", b"y\n"),
        "one-line-no-newline": (b"a", b"b", b"c"),
        "marker-like-lines": (b"a\n", b"<<<<<<< ours\n", b"=======\n"),
        "lone-cr": (b"a\rb\nc\n", b"a\rX\nc\n", b"a\rY\nc\n"),
        "add-add-common-start": (None, b"s\no\n", b"s\nt\n"),
        "add-add-same": (None, b"s\n", b"s\n"),
        "add-add-empty-and-text": (None, b"", b"a\n"),
        "add-add-nothing-in-common": (None, b"o1\no2\n", b"t1\n"),
    }
    # Every mix of CRLF / LF and with / without a last newline, on each of the three files,
    # for a conflict on the first line (no line before it) and on the last one.
    styles = list(itertools.product((b"\n", b"\r\n"), (True, False)))

    def build(lines, style):
        ending, final = style
        data = ending.join(lines) + ending
        return data if final else data[: -len(ending)]

    where = {"first": 0, "last": 2}
    for (place, at), (b, o, t) in itertools.product(
        where.items(), itertools.product(range(4), repeat=3)
    ):
        base, ours, theirs = [b"a", b"b", b"c"], [b"a", b"b", b"c"], [b"a", b"b", b"c"]
        ours[at], theirs[at] = b"O", b"T"
        cases[f"eol-{place}-{b}{o}{t}"] = (
            build(base, styles[b]),
            build(ours, styles[o]),
            build(theirs, styles[t]),
        )
    # A conflict in the middle, where the three lines that decide differ from the rest:
    # base's first line, and the line before the conflict on either side.
    for n, (first, o_before, t_before) in enumerate(itertools.product((b"\n", b"\r\n"), repeat=3)):
        cases[f"eol-mixed-{n}"] = (
            b"f" + first + b"p\nb\nz\n",
            b"f\np" + o_before + b"O\nz\n",
            b"f\np" + t_before + b"T\nz\n",
        )
    # An add/add, where base can't decide.
    for o, t in itertools.product(range(4), repeat=2):
        cases[f"eol-add-add-{o}{t}"] = (
            None,
            build([b"s", b"o"], styles[o]),
            build([b"s", b"t"], styles[t]),
        )
    return cases


FIXED = {name: case[:3] for name, case in WORKED.items()} | other_cases()
SWAPPED = {name: (b, t, o) for name, (b, o, t) in FIXED.items()}


@pytest.fixture(scope="module")
def git_fixed(tmp_path_factory):
    """Both directions of every fixed case, from one Git merge: ({name: ..}, {name: ..})."""
    root = tmp_path_factory.mktemp("lines")
    results = git_merge_lines(root, [*FIXED.values(), *SWAPPED.values()])
    return dict(zip(FIXED, results)), dict(zip(FIXED, results[len(FIXED) :]))


@pytest.mark.parametrize("name", WORKED)
def test_the_hand_written_result_is_what_git_gives(name, git_fixed):
    """A check on this file, not on tgit."""
    result = WORKED[name][3]
    assert git_fixed[0][name] == (result, b"<<<<<<<" in result)


@pytest.mark.parametrize("name", FIXED)
def test_merge_lines_matches_git(name, git_fixed):
    assert ours_merged(*FIXED[name]) == git_fixed[0][name]


@pytest.mark.parametrize("name", FIXED)
def test_merge_lines_with_the_sides_swapped_matches_git(name, git_fixed):
    assert ours_merged(*SWAPPED[name]) == git_fixed[1][name]


def mirrored(data):
    """The two halves of every conflict exchanged (LF markers, labels as in the oracle)."""
    out, ours, theirs, inside = [], [], [], None
    for line in split_lines(data):
        if line == b"<<<<<<< ours\n":
            inside = ours
        elif line == b"=======\n" and inside is ours:
            inside = theirs
        elif line == b">>>>>>> theirs\n":
            out += [b"<<<<<<< ours\n", *theirs, b"=======\n", *ours, b">>>>>>> theirs\n"]
            ours, theirs, inside = [], [], None
        elif inside is None:
            out.append(line)
        else:
            inside.append(line)
    return b"".join(out)


@pytest.mark.parametrize("name", WORKED)
def test_swapping_ours_and_theirs_mirrors_the_result(name):
    base, ours, theirs, result = WORKED[name]
    assert ours_merged(base, theirs, ours) == (mirrored(result), b"<<<<<<<" in result)


def test_the_marker_lines_carry_the_names_given():
    merge_lines = tgit_merge().merge_lines
    data, conflict = merge_lines(b"a\n", b"b\n", b"c\n", b"HEAD", "topic/caf\u00e9".encode())
    assert conflict
    assert data == b"<<<<<<< HEAD\nb\n=======\nc\n>>>>>>> topic/caf\xc3\xa9\n"


def test_add_add_of_two_crlf_files_gets_lf_markers():
    """Base has no line to judge by, so the markers are LF although both files are CRLF."""
    merged = ours_merged(b"", b"s\r\no\r\n", b"s\r\nt\r\n")
    assert merged == (b"s\r\n<<<<<<< ours\no\r\n=======\nt\r\n>>>>>>> theirs\n", True)


# --- random files ------------------------------------------------------------------------

UNIQUE = [b"line %d\n" % i for i in range(2000)]  # a line rarely occurs twice
CODE = [b"{\n", b"}\n", b"}\n", b"\n", b"\n", b"  return x\n"] + [b"line %d\n" % i for i in range(30)]
FEW = [b"{\n", b"}\n", b"\n", b"x\n", b"y\n", b"z\n"]


def random_case(rng, words, moves):
    """(base, ours, theirs): two sets of edits of one file; some CRLF, some with no newline."""
    base = [rng.choice(words) for _ in range(rng.randint(3, 30))]

    def edited():
        lines = list(base)
        for _ in range(rng.randint(1, 4)):
            at, kind = rng.randrange(len(lines) + 1), rng.random()
            if moves and kind < 0.25 and len(lines) > 4:
                block = lines[at : at + rng.randint(1, 5)]
                del lines[at : at + len(block)]
                to = rng.randrange(len(lines) + 1)
                lines[to:to] = block
            elif kind < 0.5 and at < len(lines):
                lines[at] = rng.choice(words)
            elif kind < 0.75:
                lines.insert(at, rng.choice(words))
            else:
                del lines[at : at + rng.randint(1, 2)]
        return lines

    crlf_case = rng.random() < 0.2

    def joined(lines):
        data = b"".join(lines)
        if crlf_case or rng.random() < 0.05:
            data = data.replace(b"\n", b"\r\n")
        if data.endswith(b"\n") and rng.random() < 0.15:
            data = data[: -2 if data.endswith(b"\r\n") else -1]
        return data

    return joined(base), joined(edited()), joined(edited())


def merge_all(cases):
    return [ours_merged(*case) for case in cases]


def test_random_files_with_mostly_unique_lines_match_git(scratch):
    rng = random.Random(41)
    cases = [random_case(rng, UNIQUE, moves=False) for _ in range(400)]
    ours = merge_all(cases)
    theirs = git_merge_lines(scratch, cases, guess=[data for data, _ in ours])
    conflicts = sum(conflict for _, conflict in theirs)
    assert 40 < conflicts < 360, "the cases should hold both outcomes"
    wrong = [(case, o, g) for case, o, g in zip(cases, ours, theirs) if o != g]
    assert not wrong, f"{len(wrong)} of {len(cases)} differ; first (case, tgit, git): {wrong[0]}"


def change_groups(script):
    """tgit's script as [(old start, old count, new start, new count)]."""
    groups, i, j, inside = [], 0, 0, False
    for mark, _ in script:
        if mark == b" ":
            i, j, inside = i + 1, j + 1, False
            continue
        if not inside:
            groups.append([i, 0, j, 0])
            inside = True
        if mark == b"-":
            groups[-1][1] += 1
            i += 1
        else:
            groups[-1][3] += 1
            j += 1
    return [tuple(group) for group in groups]


def git_change_groups(root, pairs):
    """The same for Git's Myers diff of each (old, new), from one `diff-tree`.

    With -U1 and not -U0: at -U0 Git first cuts off equal 1 KB tails.
    """
    run_git("init", "-q", "--bare", cwd=root)
    names = [b"f%05d" % i for i in range(len(pairs))]
    fast_import(root, [(b, None, {n: p[k] for n, p in zip(names, pairs)}) for k, b in enumerate("ab")])
    out = run_git(
        "diff-tree", "-r", "-p", "-U1", "--no-renames", "--no-indent-heuristic",
        "--diff-algorithm=myers", "a", "b",
        cwd=root,
    )  # fmt: skip
    scripts = {name: [] for name in names}
    script = None
    for line in out.split(b"\n"):
        if line.startswith(b"diff --git "):
            name, script, in_hunk = line.rsplit(b"/", 1)[1], [], False
            scripts[name] = script
        elif line.startswith(b"@@ "):
            old, new = line.split()[1:3]
            start, _, count = old[1:].partition(b",")
            new_start, _, new_count = new[1:].partition(b",")
            first_old = int(start) - (count != b"0")
            first_new = int(new_start) - (new_count != b"0")
            script.append((first_old, first_new, []))
            in_hunk = True
        elif script is not None and in_hunk and line[:1] in (b" ", b"-", b"+"):
            script[-1][2].append((line[:1], line[1:]))
    groups = []
    for name in names:
        found = []
        for first_old, first_new, body in scripts[name]:
            found += [
                (i + first_old, ic, j + first_new, jc) for i, ic, j, jc in change_groups(body)
            ]
        groups.append(found)
    return groups


def refined_pairs(case, ours_script, theirs_script):
    """The (ours lines, theirs lines) of every conflict that Git diffs once more, to narrow
    it: the walk of xdl_do_merge over the two change lists, which finds the regions of the
    two files that the changes of both sides cover."""
    base, ours, theirs = (split_lines(data) for data in case)
    s1, s2 = list(ours_script), list(theirs_script)
    regions = []  # [both sides?, start in ours, end in ours, start in theirs, end in theirs]

    def add(both, i1, e1, i2, e2):
        if regions and (i1 <= regions[-1][2] or i2 <= regions[-1][4]):
            last = regions[-1]
            if last[0] != both:
                last[0] = True
            last[2], last[4] = e1, e2
        else:
            regions.append([both, i1, e1, i2, e2])

    p = q = 0
    while p < len(s1) and q < len(s2):
        a, ac, x, xc = s1[p]
        b, bc, y, yc = s2[q]
        if a + ac < b:
            add("ours", x, x + xc, y - b + a, y - b + a + ac)
            p += 1
        elif b + bc < a:
            add("theirs", x - a + b, x - a + b + bc, y, y + yc)
            q += 1
        else:
            if not (a == b and ac == bc and ours[x : x + xc] == theirs[y : y + yc]):
                start, end = min(a, b), max(a + ac, b + bc)
                add(True, x - a + start, x + xc + end - a - ac, y - b + start, y + yc + end - b - bc)
            if a + ac <= b + bc:
                p += 1
            if b + bc <= a + ac:
                q += 1
    for a, ac, x, xc in s1[p:]:
        add("ours", x, x + xc, a + len(theirs) - len(base), a + ac + len(theirs) - len(base))
    for b, bc, y, yc in s2[q:]:
        add("theirs", b + len(ours) - len(base), b + bc + len(ours) - len(base), y, y + yc)
    return [
        (b"".join(ours[i1:e1]), b"".join(theirs[i2:e2]))
        for both, i1, e1, i2, e2 in regions
        if both is True and e1 > i1 and e2 > i2
    ]


@pytest.mark.parametrize(
    "words, seed, share", [(CODE, 42, 0.9), (FEW, 43, 0.8)], ids=["code-like", "six-lines"]
)
def test_random_files_with_repeated_lines_match_git_when_the_diffs_do(words, seed, share, tmp_path):
    """With repeated lines there are often several shortest scripts. Where each diff that the
    merge needs (the two against base, then ours against theirs inside a conflict) comes out
    of tgit as Git makes it, the merged file must be Git's too."""
    rng = random.Random(seed)
    cases = [random_case(rng, words, moves=True) for _ in range(300)]
    pairs = [(c[0], c[1]) for c in cases] + [(c[0], c[2]) for c in cases]
    ours = merge_all(cases)
    for folder in ("diffs", "refined", "merge"):
        (tmp_path / folder).mkdir()

    def as_git(a, b, git_script):
        return change_groups(compare(split_lines(a), split_lines(b))) == git_script

    gits = git_change_groups(tmp_path / "diffs", pairs)
    refined = [refined_pairs(c, gits[i], gits[300 + i]) for i, c in enumerate(cases)]
    inner = [pair for found in refined for pair in found]
    inner_same = iter([as_git(*p, g) for p, g in zip(inner, git_change_groups(tmp_path / "refined", inner))])
    same = []
    for i in range(300):
        checks = [as_git(*pairs[i], gits[i]), as_git(*pairs[300 + i], gits[300 + i])]
        checks += [next(inner_same) for _ in refined[i]]
        if all(checks):
            same.append(i)
    theirs = git_merge_lines(tmp_path / "merge", cases, guess=[data for data, _ in ours])
    assert len(same) >= share * 300, f"tgit's diffs are Git's in only {len(same)} of 300"
    wrong = [(cases[i], ours[i], theirs[i]) for i in same if ours[i] != theirs[i]]
    assert not wrong, f"{len(wrong)} of {len(same)} differ; first (case, tgit, git): {wrong[0]}"
