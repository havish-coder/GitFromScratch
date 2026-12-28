"""M3 piece 1: the diff algorithm (`tgit.diff`: split_lines, compare, unified).

Two oracles. A plain LCS table, in this file, says how short an edit script can be. Real Git
says what the hunks look like, on inputs that have only one shortest script (with several,
tgit may pick another one than Git, so those are checked with `git apply` instead).
"""

import importlib
import random
import re
import time
import tracemalloc

import pytest

from conftest import run_git


def tgit_diff():
    """Imported inside each test, so a missing module fails tests, not collection."""
    return importlib.import_module("tgit.diff")


# --- the oracles ------------------------------------------------------------------------


def lcs_table(a, b):
    table = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i, x in enumerate(a, 1):
        for j, y in enumerate(b, 1):
            table[i][j] = table[i - 1][j - 1] + 1 if x == y else max(table[i - 1][j], table[i][j - 1])
    return table


def count_minimal_scripts(a, b):
    """How many different ways to keep a longest common subsequence.

    Counting paths through the table would overcount ("-x +y" and "+y -x" are one script),
    so this counts sets of matched pairs, by inclusion-exclusion.
    """
    L = lcs_table(a, b)
    count = [[1] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            here, total = L[i][j], 0
            if L[i - 1][j] == here:
                total += count[i - 1][j]
            if L[i][j - 1] == here:
                total += count[i][j - 1]
            if L[i - 1][j - 1] == here:
                total -= count[i - 1][j - 1]
            if a[i - 1] == b[j - 1] and L[i - 1][j - 1] + 1 == here:
                total += count[i - 1][j - 1]
            count[i][j] = total
    return count[-1][-1]


def shortest_length(a, b):
    """Deleted plus inserted lines, by a bit-parallel LCS: fast enough for 10,000 lines."""
    where = {}
    for i, x in enumerate(a):
        where[x] = where.get(x, 0) | (1 << i)
    full = (1 << len(a)) - 1
    row = full
    for y in b:
        hit = row & where.get(y, 0)
        row = ((row + hit) | (row - hit)) & full
    return len(a) + len(b) - 2 * (len(a) - bin(row).count("1"))


def test_the_oracles_agree_on_hand_cases():
    assert count_minimal_scripts([b"x"], [b"y"]) == 1
    assert count_minimal_scripts([b"a"], [b"a", b"a"]) == 2
    assert count_minimal_scripts([b"a", b"b"], [b"b", b"a"]) == 2
    assert shortest_length(list("abcabba"), list("cbabac")) == 5


# --- split_lines ------------------------------------------------------------------------

SPLIT_CASES = {
    "empty": (b"", []),
    "one-newline": (b"\n", [b"\n"]),
    "blank-lines": (b"a\n\n\nb\n", [b"a\n", b"\n", b"\n", b"b\n"]),
    "no-final-newline": (b"a\nb", [b"a\n", b"b"]),
    "crlf": (b"a\r\nb\r\n", [b"a\r\n", b"b\r\n"]),
    "lone-cr": (b"a\rb\r", [b"a\rb\r"]),
    "nul": (b"a\0b\n\0", [b"a\0b\n", b"\0"]),
    "vertical-tab-form-feed": (b"a\x0bb\x0cc\n", [b"a\x0bb\x0cc\n"]),
    "separators": (b"a\x1cb\x1dc\x1ed\x85e\n", [b"a\x1cb\x1dc\x1ed\x85e\n"]),
    "u2028": ("a\u2028b\u2029c\n".encode(), ["a\u2028b\u2029c\n".encode()]),
    "invalid-utf8": (b"\xff\xfe\x80\n\xc3", [b"\xff\xfe\x80\n", b"\xc3"]),
}


@pytest.mark.parametrize("name", SPLIT_CASES)
def test_split_lines_ends_a_line_at_lf_only(name):
    data, lines = SPLIT_CASES[name]
    assert tgit_diff().split_lines(data) == lines
    assert b"".join(lines) == data


def test_split_lines_joins_back_to_the_input():
    split_lines = tgit_diff().split_lines
    rng = random.Random(1)
    for _ in range(200):
        data = bytes(rng.choice(b"a\n\r\0\x0b\x0c\xe2\x80\xa8\xff") for _ in range(rng.randrange(40)))
        lines = split_lines(data)
        assert b"".join(lines) == data
        assert all(line.endswith(b"\n") for line in lines[:-1])
        assert all(line and b"\n" not in line[:-1] for line in lines)


# --- compare ----------------------------------------------------------------------------


def check_script(script, old, new, length):
    assert [line for mark, line in script if mark in (b" ", b"-")] == old
    assert [line for mark, line in script if mark in (b" ", b"+")] == new
    assert {mark for mark, _ in script} <= {b" ", b"-", b"+"}
    marks = b"".join(mark for mark, _ in script)
    assert b"+-" not in marks, f"a '-' after a '+' in one change: {marks}"
    assert len(marks) - marks.count(b" ") == length, "not the shortest script"


def random_pairs(seed, count, unique_lines):
    rng = random.Random(seed)
    serial = 0
    for _ in range(count):
        alphabet = [b"a\n", b"b\n", b"c\n", b"d\n"][: rng.randint(2, 4)]
        sides = []
        for _side in range(2):
            lines = [rng.choice(alphabet) for _ in range(rng.randint(0, 12))]
            if unique_lines:
                for _ in range(rng.randint(1, 4)):
                    serial += 1
                    lines.insert(rng.randint(0, len(lines)), b"only %d\n" % serial)
            if lines and rng.random() < 0.15:
                lines[-1] = lines[-1][:-1]
            sides.append(lines)
        yield sides


@pytest.mark.parametrize("unique_lines", [False, True], ids=["small-alphabet", "with-unique-lines"])
def test_compare_is_as_short_as_the_lcs_table_says(unique_lines):
    compare = tgit_diff().compare
    for old, new in random_pairs(seed=2, count=500, unique_lines=unique_lines):
        length = len(old) + len(new) - 2 * lcs_table(old, new)[-1][-1]
        try:
            check_script(compare(list(old), list(new)), old, new, length)
        except AssertionError as error:
            raise AssertionError(f"old={old} new={new}: {error}") from None


def test_compare_of_empty_and_equal_inputs():
    compare = tgit_diff().compare
    assert compare([], []) == []
    assert compare([b"a\n"], [b"a\n"]) == [(b" ", b"a\n")]
    assert compare([], [b"a\n"]) == [(b"+", b"a\n")]
    assert compare([b"a\n"], []) == [(b"-", b"a\n")]
    assert compare([b"a\n"], [b"a"]) == [(b"-", b"a\n"), (b"+", b"a")]


def test_myers_paper_example_has_length_5():
    old = [bytes([c]) + b"\n" for c in b"ABCABBA"]
    new = [bytes([c]) + b"\n" for c in b"CBABAC"]
    check_script(tgit_diff().compare(old, new), old, new, 5)


# --- unified, byte for byte -------------------------------------------------------------


def numbered(count, prefix=b"  line "):
    """Indented, so no line counts as a "function" line."""
    return [prefix + b"%d\n" % i for i in range(1, count + 1)]


def edit(lines, *positions):
    """Join the lines, with the 1-based `positions` replaced by new text."""
    out = list(lines)
    for p in positions:
        out[p - 1] = b"  changed %d\n" % p
    return b"".join(out)


def byte_cases():
    base = numbered(20)
    text = b"".join(base)
    cases = {
        "change-at-start": (text, edit(base, 1)),
        "change-in-middle": (text, edit(base, 10)),
        "change-at-end": (text, edit(base, 20)),
        "one-line": (b"a\n", b"b\n"),
        "insert-a-line": (text, b"".join(base[:7] + [b"  extra\n"] + base[7:])),
        "delete-a-line": (text, b"".join(base[:7] + base[8:])),
        "insert-at-top": (text, b"  extra\n" + text),
        "append-at-end": (text, text + b"  extra\n"),
        "empty-to-one-line": (b"", b"a\n"),
        "empty-to-lines": (b"", b"a\nb\nc\n"),
        "one-line-to-empty": (b"a\n", b""),
        "lines-to-empty": (b"a\nb\nc\n", b""),
        "empty-to-no-newline": (b"", b"a"),
        "no-newline-to-empty": (b"a", b""),
        "only-newline-added": (b"a\nb", b"a\nb\n"),
        "only-newline-removed": (b"a\nb\n", b"a\nb"),
        "context-line-has-no-newline": (b"a\nb\nc", b"x\nb\nc"),
        "no-newline-far-from-change": (text[:-1], edit(base, 2)[:-1]),
        "crlf": (b"one\r\ntwo\r\nthree\r\n", b"one\r\n2\r\nthree\r\n"),
        "lf-to-crlf-one-line": (b"one\ntwo\nthree\n", b"one\ntwo\r\nthree\n"),
        "lone-cr": (b"a\rb\nc\n", b"a\rB\nc\n"),
        "invalid-utf8": (b"\xff\xfe\n\x80 two\nthree\n", b"\xff\xfe\n\xc3 2\nthree\n"),
    }
    for old_end, old_tail in (("nl", b"\n"), ("no-nl", b"")):
        for new_end, new_tail in (("nl", b"\n"), ("no-nl", b"")):
            cases[f"last-line-changed-{old_end}-to-{new_end}"] = (
                b"a\nb\nc" + old_tail,
                b"a\nb\nC" + new_tail,
            )
    # Two changes with `gap` unchanged lines between them: Git decides where hunks merge.
    for gap in range(0, 11):
        cases[f"two-changes-gap-{gap}"] = (text, edit(base, 4, 5 + gap))

    def with_heading(heading, ending=b"\n", at=2, change=12):
        lines = numbered(20)
        lines[at - 1] = heading + ending
        return b"".join(lines), edit(lines, change)

    cases.update(
        {
            "function-match": with_heading(b"def clean(rows):"),
            "function-underscore": with_heading(b"_private = {"),
            "function-dollar": with_heading(b"$scope {"),
            "function-no-match-digit-or-brace": with_heading(b"1 + 1 {"),
            "function-no-match-comment": with_heading(b"# def not_this():"),
            "function-no-match-indented": with_heading(b"    def method(self):"),
            "function-no-match-high-byte": with_heading(b"\xc3\xa9t\xc3\xa9():"),
            "function-long-line": with_heading(b"def " + b"abcdefghij" * 15 + b"():"),
            "function-long-multibyte": with_heading(b"d" + "\u00e9".encode() * 60),
            "function-space-at-cut": with_heading(b"d" * 75 + b"          tail"),
            "function-trailing-blanks": with_heading(b"def spaced():  \t "),
            "function-crlf": with_heading(b"def windows():", ending=b"\r\n"),
            "function-invalid-utf8": with_heading(b"def f\xff\xfe():"),
            "function-space-before-invalid": with_heading(b"def g \xff"),
            "function-noncharacter": with_heading("def h\uffff():".encode()),
            "function-surrogate": with_heading(b"def i\xed\xa0\x80():"),
            "function-just-above-hunk": with_heading(b"def near():", at=8),
            "function-first-context-line": with_heading(b"def in_context():", at=9),
            "function-form-feed-is-no-blank": with_heading(b"def feed():\x0c"),
        }
    )
    long = numbered(40)
    long[1] = b"def only_one():\n"
    cases["function-found-before-an-earlier-hunk"] = (b"".join(long), edit(long, 10, 30))
    long = list(long)
    long[17] = b"class Second:\n"
    cases["function-differs-per-hunk"] = (b"".join(long), edit(long, 10, 30))
    cases["function-nearest-of-two"] = (b"".join(long), edit(long, 30))
    long = numbered(40)
    long[6] = b"def context_of_the_first_hunk():\n"
    cases["function-in-an-earlier-hunks-context"] = (b"".join(long), edit(long, 10, 30))
    return cases


BYTE_CASES = byte_cases()


@pytest.fixture(scope="module")
def git_hunks(tmp_path_factory):
    """One `git diff` over all the cases; returns {name: the bytes from the first `@@`}."""
    folder = tmp_path_factory.mktemp("bytes")
    for side in ("old", "new"):
        (folder / side).mkdir()
    for name, (old, new) in BYTE_CASES.items():
        (folder / "old" / name).write_bytes(old)
        (folder / "new" / name).write_bytes(new)
    result = run_git(
        "diff", "--no-index", "--no-renames", "--no-indent-heuristic", "old", "new",
        cwd=folder, check=False,
    )  # fmt: skip
    assert result.returncode == 1, result.stderr  # 1 means "there are differences"
    hunks = {}
    for block in (b"\n" + result.stdout).split(b"\ndiff --git ")[1:]:
        name = block.split(b"\n", 1)[0].rsplit(b"/", 1)[1].decode()
        start = block.find(b"\n@@ ")
        assert start >= 0, block
        body = block[start + 1 :]
        hunks[name] = body if body.endswith(b"\n") else body + b"\n"
    assert set(hunks) == set(BYTE_CASES)
    return hunks


@pytest.mark.parametrize("name", BYTE_CASES)
def test_unified_matches_git_byte_for_byte(name, git_hunks):
    old, new = BYTE_CASES[name]
    assert count_minimal_scripts(lf_lines(old), lf_lines(new)) == 1, "several shortest scripts"
    assert tgit_diff().unified(old, new) == git_hunks[name]


@pytest.mark.parametrize("data", [b"", b"a\n", b"a", b"a\r\nb\0\xff\n"])
def test_unified_of_equal_inputs_is_empty(data):
    assert tgit_diff().unified(data, data) == b""


# --- unified on longer files: header numbers and `git apply` ----------------------------

HEADER = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: [^\n]*)?\n")


def lf_lines(data):
    """The test's own split: a line ends at "\\n" and nowhere else."""
    parts = data.split(b"\n")
    return [part + b"\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def check_hunks(patch, old, new):
    """The numbers agree with the body, the body with both files, and nothing is left out."""
    lines = patch.split(b"\n")
    assert lines.pop() == b""
    a, b = lf_lines(old), lf_lines(new)
    at_old = at_new = changed = i = 0
    while i < len(lines):
        match = HEADER.fullmatch(lines[i] + b"\n")
        assert match, f"not a hunk header: {lines[i]!r}"
        old_start, old_count, new_start, new_count = (
            1 if n is None else int(n) for n in match.groups()
        )
        assert match[2] != b"1" and match[4] != b"1", "a count of 1 is not written"
        i += 1
        body = []  # [mark, line]
        while i < len(lines) and not lines[i].startswith(b"@@"):
            if lines[i] == rb"\ No newline at end of file":
                body[-1][1] = body[-1][1][:-1]
            else:
                body.append([lines[i][:1], lines[i][1:] + b"\n"])
            i += 1
        before = [line for mark, line in body if mark != b"+"]
        after = [line for mark, line in body if mark != b"-"]
        assert (len(before), len(after)) == (old_count, new_count)
        first_old = old_start - 1 if old_count else old_start
        first_new = new_start - 1 if new_count else new_start
        assert a[first_old : first_old + old_count] == before
        assert b[first_new : first_new + new_count] == after
        assert a[at_old:first_old] == b[at_new:first_new], "a difference outside the hunks"
        at_old, at_new = first_old + old_count, first_new + new_count
        marks = b"".join(mark for mark, _ in body)
        assert len(marks) - len(marks.lstrip(b" ")) <= 3
        assert len(marks) - len(marks.rstrip(b" ")) <= 3
        changed += len(marks) - marks.count(b" ")
    assert a[at_old:] == b[at_new:], "a difference after the last hunk"
    assert changed == shortest_length(a, b), "not the shortest script"


def random_file_pair(rng):
    """100 to 300 lines with repeats and unique lines, then a few random edits."""
    common = [b"\n", b"}\n", b"    pass\n", b"def f():\n", b"  x = 1\r\n", b"\xff\n", b"a\rb\n"]

    def line():
        return rng.choice(common) if rng.random() < 0.5 else b"  v%d\n" % rng.randrange(10**9)

    old = [line() for _ in range(rng.randint(100, 300))]
    new = list(old)
    for _ in range(rng.randint(1, 15)):
        at = rng.randrange(len(new))
        new[at : at + rng.randint(0, 4)] = [line() for _ in range(rng.randint(0, 4))]
    old_bytes, new_bytes = b"".join(old), b"".join(new)
    if rng.random() < 0.25:
        old_bytes = old_bytes[:-1]
    if rng.random() < 0.25:
        new_bytes = new_bytes[:-1]
    return old_bytes, new_bytes


def test_unified_on_random_edits_applies_with_git_both_ways(git, scratch):
    unified = tgit_diff().unified
    rng = random.Random(3)
    pairs = {f"f{i:03}": random_file_pair(rng) for i in range(60)}
    patch = []
    for name, (old, new) in pairs.items():
        hunks = unified(old, new)
        if old == new:
            assert hunks == b""
            continue
        try:
            check_hunks(hunks, old, new)
        except AssertionError as error:
            raise AssertionError(f"{name}: {error}") from None
        head = f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n".encode()
        patch.append(head + hunks)
        (scratch / name).write_bytes(old)
    (scratch / "all.patch").write_bytes(b"".join(patch))

    for flags, side in (([], 1), (["-R"], 0)):
        git("apply", "--whitespace=nowarn", *flags, "all.patch", cwd=scratch)
        for name, pair in pairs.items():
            if (scratch / name).exists():
                assert (scratch / name).read_bytes() == pair[side], f"{name} {flags}"


# --- which of several shortest scripts: the one Git shows, nearly always -----------------


def code_like(rng, functions):
    lines = []
    for number in range(functions):
        lines += [b"def step_%d(rows):\n" % number, b"    out = []\n"]
        lines += [b"    out.append(rows[%d])\n" % rng.randrange(9) for _ in range(rng.randint(1, 4))]
        lines += [b"    return out\n", b"\n"]
    return lines


def edited_like_a_person(rng, lines):
    """One to three edits: a block copied, removed or moved, or a few lines changed."""
    new = list(lines)
    for _ in range(rng.randint(1, 3)):
        at, size, to = rng.randrange(len(new)), rng.randint(1, 8), rng.randrange(len(new))
        kind = rng.choice(["copy", "remove", "move", "change"])
        block = new[at : at + size]
        if kind in ("remove", "move"):
            del new[at : at + size]
        if kind in ("copy", "move"):
            new[to:to] = block
        if kind == "change":
            new[at : at + 1] = [b"    changed = %d\n" % rng.randrange(99)]
    return new


def test_ordinary_edits_look_as_git_shows_them(scratch, git):
    """Without sliding, or with half of it, far fewer are equal (about 60 to 85 percent)."""
    rng = random.Random(8)
    pairs = {}
    for number in range(200):
        old = code_like(rng, 8)
        pairs["f%03d" % number] = (b"".join(old), b"".join(edited_like_a_person(rng, old)))
    for side, name in enumerate(("old", "new")):
        (scratch / name).mkdir()
        for file, pair in pairs.items():
            (scratch / name / file).write_bytes(pair[side])
    options = ("--no-index", "--no-renames", "--no-indent-heuristic", "--minimal")
    result = git("diff", *options, "old", "new", cwd=scratch, check=False)
    hunks = dict.fromkeys(pairs, b"")
    for block in (b"\n" + result.stdout).split(b"\ndiff --git ")[1:]:
        name = block.split(b"\n", 1)[0].rsplit(b"/", 1)[1].decode()
        hunks[name] = block[block.index(b"\n@@ ") + 1 :].rstrip(b"\n") + b"\n"
    unified = tgit_diff().unified
    equal = sum(unified(*pairs[name]).rstrip(b"\n") == hunks[name].rstrip(b"\n") for name in pairs)
    assert equal >= 190, f"{equal} of 200"


# --- a run of changes goes back beside the other file's ----------------------------------

# Sliding alone moves a run of changed lines as far down as it goes. Git then moves it back up
# to the last place where it is beside a run of changes in the other file, so that the two
# show as one change. Each of these has one of its lines in the wrong place without that step.
SLID_BACK = {
    "replaced-before-an-equal-line": (b"a\na\n", b"b\na\n"),
    "replaced-line-becomes-a-copy-of-the-next": (b"a\nb\n", b"b\nb\n"),
    "two-lines-for-one": (b"b\nb\n", b"a\na\nb\n"),
    "one-line-for-two": (b"a\na\na\n", b"b\na\n"),
    "a-different-line-after-the-change": (b"a\nb\nc\n", b"c\nc\n"),
    "three-equal-lines": (b"b\nb\nb\n", b"{\nb\n"),
    "between-unchanged-lines": (b"top\n}\n}\nend\n", b"top\nx\n}\nend\n"),
    # It passes two runs of the other file: it goes back to the last one, not the first.
    "beside-the-last-of-two-runs": (b"a\na\n", b"b\na\nb\n"),
    # The old file is slid before the new one: the other order gives other hunks.
    "old-file-is-slid-first": (b"a\nb\nb\na\n", b"b\na\na\n"),
}


@pytest.fixture(scope="module")
def git_slid_back(tmp_path_factory):
    folder = tmp_path_factory.mktemp("slid")
    for side, name in enumerate(("old", "new")):
        (folder / name).mkdir()
        for case, pair in SLID_BACK.items():
            (folder / name / case).write_bytes(pair[side])
    options = ("--no-index", "--no-renames", "--no-indent-heuristic", "--minimal")
    result = run_git("diff", *options, "old", "new", cwd=folder, check=False)
    hunks = {}
    for block in (b"\n" + result.stdout).split(b"\ndiff --git ")[1:]:
        name = block.split(b"\n", 1)[0].rsplit(b"/", 1)[1].decode()
        hunks[name] = block[block.index(b"\n@@ ") + 1 :].rstrip(b"\n") + b"\n"
    assert set(hunks) == set(SLID_BACK)
    return hunks


@pytest.mark.parametrize("name", SLID_BACK)
def test_a_run_of_changes_is_slid_back_beside_the_other_files_run(name, git_slid_back):
    assert tgit_diff().unified(*SLID_BACK[name]) == git_slid_back[name]


@pytest.mark.parametrize("name", SLID_BACK)
def test_sliding_back_keeps_the_script_shortest_and_right(name):
    old, new = map(lf_lines, SLID_BACK[name])
    length = len(old) + len(new) - 2 * lcs_table(old, new)[-1][-1]
    check_script(tgit_diff().compare(old, new), old, new, length)


# --- more edits than are searched in one go ---------------------------------------------


def rebuilds(script, old, new):
    return [line for mark, line in script if mark != b"+"] == list(old) and [
        line for mark, line in script if mark != b"-"
    ] == list(new)


@pytest.mark.parametrize("limit", [1, 2, 5])
def test_a_search_cut_into_parts_still_gives_a_right_script(limit, monkeypatch):
    diff = tgit_diff()
    monkeypatch.setattr(diff, "MAX_EDITS", limit)
    longer = 0
    for old, new in random_pairs(seed=6, count=2000, unique_lines=False):
        script = diff.compare(list(old), list(new))
        assert rebuilds(script, old, new), (old, new)
        shortest = len(old) + len(new) - 2 * lcs_table(old, new)[-1][-1]
        edits = sum(mark != b" " for mark, _ in script)
        assert edits >= shortest
        longer += edits > shortest
        if shortest <= limit:
            assert edits == shortest, (old, new)
    assert longer < 1500  # each part goes on from the best point, so most stay shortest


def test_a_large_file_sorted_another_way_is_searched_in_parts(monkeypatch):
    """Time and memory grow with the square of the edits in one search, so none may pass the
    limit. (20,000 rows in one search: more than 100 s and 1.3 GB.)"""
    diff = tgit_diff()
    real, searches = diff._search, []

    def counted(a, b):
        found = real(a, b)
        searches.append(len(found[0]))
        return found

    monkeypatch.setattr(diff, "_search", counted)
    old = [b"%d,row\n" % i for i in range(3500)]
    new = list(old)
    random.Random(7).shuffle(new)
    script = diff.compare(old, new)
    assert diff.MAX_EDITS == 4000 and searches[0] == 4000
    assert len(searches) == 2 and searches[1] < 4000
    assert rebuilds(script, old, new)
    assert sum(mark != b" " for mark, _ in script) <= 1.01 * shortest_length(old, new)


def test_a_part_ends_at_the_point_nearest_to_the_corner(monkeypatch):
    """After one edit the best path has kept nine lines; any other end would throw them away."""
    diff = tgit_diff()
    monkeypatch.setattr(diff, "MAX_EDITS", 1)
    kept = [b"%d\n" % i for i in range(9)]
    for old, new in (
        ([b"x\n", *kept, b"y\n", b"z\n"], [*kept, b"z\n", b"y\n", b"x\n"]),
        ([*kept, b"z\n", b"y\n", b"x\n"], [b"x\n", *kept, b"y\n", b"z\n"]),
    ):
        script = diff.compare(old, new)
        assert rebuilds(script, old, new)
        assert [line for mark, line in script if mark == b" "][:9] == kept


# --- speed, memory, no recursion limit --------------------------------------------------
# Time limits are 3 times the plan's budget.


def timed_unified(old, new, limit):
    """Run unified on two line lists, check the time and that the script is shortest."""
    unified = tgit_diff().unified
    old_bytes, new_bytes = b"".join(old), b"".join(new)
    start = time.perf_counter()
    patch = unified(old_bytes, new_bytes)
    seconds = time.perf_counter() - start
    assert seconds < limit, f"{seconds:.1f} s, limit {limit} s"
    changed = sum(line[:1] in (b"-", b"+") for line in patch.split(b"\n"))
    assert changed == shortest_length(old, new)


def unrelated(tag, count=5000):
    """A file that shares only blank lines and closing braces with another `tag`."""
    rng = random.Random(tag)
    return [
        rng.choice([b"\n", b"}\n"]) if rng.random() < 0.2 else b"%s %d\n" % (tag.encode(), i)
        for i in range(count)
    ]


def test_10000_lines_with_100_edits_take_under_3_seconds():
    rng = random.Random(4)
    old = [b"\n" if i % 7 == 0 else b"line %d\n" % i for i in range(10_000)]
    new = list(old)
    for at in rng.sample(range(10_000), 100):
        new[at] = b"edited %d\n" % at
    timed_unified(old, new, 3)


def test_two_unrelated_5000_line_files_take_under_3_seconds():
    timed_unified(unrelated("left"), unrelated("right"), 3)


def shuffled_2000():
    """Every line is on both sides, so nothing can be set aside: a long edit script."""
    old = [b"line %d\n" % i for i in range(2000)]
    new = list(old)
    random.Random(5).shuffle(new)
    return old, new


def test_2000_lines_in_shuffled_order_take_under_30_seconds():
    timed_unified(*shuffled_2000(), 30)


def test_2000_lines_in_shuffled_order_use_under_300_mb():
    unified = tgit_diff().unified
    old, new = map(b"".join, shuffled_2000())
    tracemalloc.start()
    try:
        unified(old, new)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 300 * 1024 * 1024, f"peak {peak >> 20} MB"


def test_20000_lines_with_nothing_in_common_do_not_recurse():
    old = [b"old %d\n" % i for i in range(20_000)]
    new = [b"new %d\n" % i for i in range(20_000)]
    check_script(tgit_diff().compare(old, new), old, new, 40_000)


@pytest.mark.parametrize("side", ["old", "new"])
def test_20000_lines_against_an_empty_file_do_not_recurse(side):
    lines = [b"line %d\n" % i for i in range(20_000)]
    old, new = (lines, []) if side == "old" else ([], lines)
    check_script(tgit_diff().compare(old, new), old, new, 20_000)


def test_20000_common_lines_between_two_changes_do_not_recurse():
    middle = [b"line %d\n" % i for i in range(20_000)]
    old = [b"first\n", *middle, b"last\n"]
    new = [b"FIRST\n", *middle, b"LAST\n"]
    check_script(tgit_diff().compare(old, new), old, new, 4)


def test_20000_equal_lines_that_the_core_must_walk_do_not_recurse():
    """No common start or end and no one-sided line, so nothing is removed beforehand."""
    middle = [b"line %d\n" % i for i in range(20_000)]
    old = [b"x\n", *middle, b"y\n"]
    new = [b"y\n", *middle, b"x\n"]
    check_script(tgit_diff().compare(old, new), old, new, 4)


def test_a_limit_stops_the_search_but_changes_no_answer_below_it():
    diff = importlib.import_module("tgit.diff")
    old = [b"%d\n" % n for n in range(300)]
    new = old[::-1]  # nothing to take away before the search: 598 edits
    script = diff.compare(old, new)
    edits = sum(mark != b" " for mark, _ in script)
    assert diff.compare(old, new, limit=edits) == script
    with pytest.raises(diff.TooDifferent):
        diff.compare(old, new, limit=edits - 1)
    assert diff.unified(b"".join(old), b"".join(new), edits) == diff.unified(b"".join(old), b"".join(new))


# --- the budget of work -----------------------------------------------------------------

# Two deletions: the search looks at 1, 2 and then 3 diagonals, and the last one of the
# third round is the corner, so there are 6 however a round is counted.
SIX_OLD, SIX_NEW = [b"a\n", b"b\n", b"a\n", b"b\n"], [b"b\n", b"a\n"]


def test_work_counts_the_diagonals():
    diff = tgit_diff()
    work = diff.Work(10)
    diff.compare(SIX_OLD, SIX_NEW, work=work)
    assert work.left == 4
    diff.compare(SIX_OLD, SIX_NEW, work=diff.Work(6))  # just enough
    with pytest.raises(diff.TooDifferent):
        diff.compare(SIX_OLD, SIX_NEW, work=diff.Work(5))


def test_compares_share_their_work():
    diff = tgit_diff()
    work = diff.Work(11)
    diff.compare(SIX_OLD, SIX_NEW, work=work)
    with pytest.raises(diff.TooDifferent):
        diff.compare(SIX_OLD, SIX_NEW, work=work)
    assert work.left >= 0


def test_work_that_is_enough_changes_no_answer():
    diff = tgit_diff()
    rng = random.Random(3)
    old, new = [[b"%d\n" % rng.randrange(8) for _ in range(200)] for _ in range(2)]
    assert diff.compare(old, new, work=diff.Work(10**9)) == diff.compare(old, new)


def test_lines_that_only_one_side_has_cost_no_work():
    diff = tgit_diff()
    old = [b"old %d\n" % n for n in range(500)]
    new = [b"new %d\n" % n for n in range(500)]
    work = diff.Work(0)
    assert diff.compare(old, new, work=work) == diff.compare(old, new) and work.left == 0
