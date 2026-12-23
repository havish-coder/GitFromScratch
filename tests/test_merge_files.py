"""M4 piece 3: merging three snapshots of files (`tgit.merge.merge_files`).

The oracle is `git merge-tree -z` (helpers in test_merge_lines.py): its result tree, its
stages of the conflicted paths and its "Auto-merging" messages. Clashes of names have no
oracle: Git renames a file out of the way, or keeps two names Windows can't hold, where
tgit must stop with TgitError.
"""

import itertools
import time

import pytest

from test_merge_lines import git_merge, read_blobs, tgit_merge
from tgit.objects import hash_object, read_object, write_object
from tgit.repo import TgitError, init


def run(repo, base, ours, theirs, our_name=b"ours", their_name=b"theirs"):
    return tgit_merge().merge_files(repo, base, ours, theirs, our_name, their_name)


def stored(repo, snapshot):
    """{path: content} -> {path: blob hash}, the blobs written to tgit's store."""
    return {path: write_object(repo, "blob", data) for path, data in snapshot.items()}


def unstored(snapshot):
    """The same with nothing written: reading any of these blobs raises."""
    return {path: hash_object("blob", data) for path, data in snapshot.items()}


def check_against_git(result, repo, inputs, git_result, git_root):
    """The whole of `Merged` against Git. `inputs` are the three {path: hash}."""
    files, stages, merged_paths = git_result
    assert result.files == files
    assert result.conflicts == stages
    assert list(result.opened) == merged_paths
    known = {oid for side in inputs for oid in side.values()}
    made = set(result.files.values()) - known
    assert made <= set(result.blobs), "a merged content is missing from `blobs`"
    assert set(result.blobs) <= set(result.files.values())
    for oid, data in result.blobs.items():
        assert hash_object("blob", data) == oid
    wanted = read_blobs(git_root, result.blobs) if result.blobs else {}
    assert result.blobs == wanted


# --- every row of the table --------------------------------------------------------------


def numbered(*changes):
    """Ten lines, with (line number, new text) changes."""
    lines = [b"line %d\n" % i for i in range(10)]
    for at, new in changes:
        lines[at] = new + b"\n"
    return b"".join(lines)


# family: the contents O (the usual base), A and B
FAMILIES = {
    "far": {"O": numbered(), "A": numbered((1, b"from A")), "B": numbered((8, b"from B"))},
    "near": {"O": numbered(), "A": numbered((5, b"from A")), "B": numbered((5, b"from B"))},
    "empty": {"O": b"", "A": b"a\n", "B": b"b\n"},
    "binary": {"O": b"\0O\n", "A": b"\0A\n", "B": b"\0B\n"},
}
# Absent ("-"), O, A or B on each of base, ours and theirs.
ROWS = ["".join(r) for r in itertools.product("-OAB", repeat=3) if r != ("-", "-", "-")]


def row_snapshots(row):
    """The three {path: content} for one row: one path for every family."""
    sides = [{}, {}, {}]
    for family, contents in FAMILIES.items():
        for side, letter in zip(sides, row):
            if letter != "-":
                side[f"{family}-{row}".encode()] = contents[letter]
    return sides


@pytest.fixture(scope="module")
def table(tmp_path_factory):
    """Git merges all the rows at once; the same blobs are in one tgit store."""
    git_root = tmp_path_factory.mktemp("table-git")
    repo = init(tmp_path_factory.mktemp("table-tgit"))
    sides = [{}, {}, {}]
    for row in ROWS:
        for all_rows, one_row in zip(sides, row_snapshots(row)):
            all_rows.update(one_row)
    git_result = git_merge(git_root, *sides)
    return git_root, repo, [stored(repo, side) for side in sides], git_result


def only(row, mapping):
    return {path: value for path, value in mapping.items() if path.decode().endswith("-" + row)}


def test_the_table_holds_clean_merges_and_every_kind_of_conflict(table):
    """A check on this file: what Git made of it."""
    _, _, _, (files, stages, merged_paths) = table
    assert b"far-OAB" in merged_paths and b"far-OAB" not in stages
    assert b"near-OAB" in stages and b"near--AB" in stages and b"binary-OAB" in stages
    assert stages[b"far-OA-"][2] is None and stages[b"far-O-B"][1] is None
    assert stages[b"empty-OAB"][0] == hash_object("blob", b"")
    assert b"far-OO-" not in files and b"far-OOA" in files


@pytest.mark.parametrize("row", ROWS)
def test_one_row_of_the_table_matches_git(row, table):
    """The letters are base, ours, theirs."""
    git_root, repo, sides, (files, stages, merged_paths) = table
    inputs = [only(row, side) for side in sides]
    wanted = (only(row, files), only(row, stages), [p for p in merged_paths if p in only(row, files)])
    check_against_git(run(repo, *inputs), repo, inputs, wanted, git_root)


def test_the_whole_table_at_once_matches_git(table):
    git_root, repo, sides, git_result = table
    result = run(repo, *sides)
    assert result._fields == ("files", "blobs", "conflicts", "opened")
    check_against_git(result, repo, sides, git_result, git_root)


def test_three_empty_snapshots_merge_to_nothing(scratch):
    result = run(init(scratch), {}, {}, {})
    assert (result.files, result.blobs, result.conflicts, list(result.opened)) == ({}, {}, {}, [])


def check_case_with_git(tmp_path, base, ours, theirs):
    """Run Git and tgit on three {path: content} and compare everything."""
    git_root = tmp_path / "git"
    git_root.mkdir()
    repo = init(tmp_path / "work")
    inputs = [stored(repo, side) for side in (base, ours, theirs)]
    git_result = git_merge(git_root, base, ours, theirs)
    result = run(repo, *inputs)
    check_against_git(result, repo, inputs, git_result, git_root)
    return result


def test_renames_are_not_followed(tmp_path):
    result = check_case_with_git(
        tmp_path, {b"a": numbered()}, {b"b": numbered()}, {b"a": numbered((1, b"changed"))}
    )
    assert set(result.files) == {b"a", b"b"} and set(result.conflicts) == {b"a"}


def test_names_with_spaces_and_non_english_letters(tmp_path):
    names = ["my file.txt", "caf\u00e9 notes/na\u00efve list.txt", "\u043f\u0430\u043f\u043a\u0430/\u6587.txt"]
    base, ours, theirs = {}, {}, {}
    for name in names:
        for family in ("far", "near"):
            path = f"{family} {name}".encode()
            base[path], ours[path], theirs[path] = (FAMILIES[family][k] for k in "OAB")
    result = check_case_with_git(tmp_path, base, ours, theirs)
    assert len(result.conflicts) == 3 and len(result.opened) == 6


def test_the_names_given_are_in_the_markers(tmp_path):
    repo = init(tmp_path)
    inputs = [stored(repo, {b"f": data}) for data in (b"a\n", b"b\n", b"c\n")]
    result = run(repo, *inputs, our_name=b"HEAD", their_name=b"topic")
    assert result.blobs[result.files[b"f"]] == b"<<<<<<< HEAD\nb\n=======\nc\n>>>>>>> topic\n"


# --- binary files ------------------------------------------------------------------------


def with_byte(offset, byte, first, last):
    """Lines of text with `byte` at `offset`; the first and the last line are given."""
    head = first + b"\n" + b"x" * 49 + b"\n"
    head += b"y" * (offset - len(head))
    return head + byte + b"\n" + b"middle\n" * 5 + last + b"\n"


@pytest.mark.parametrize("offset", [7999, 8000])
@pytest.mark.parametrize("which", [0, 1, 2], ids=["base", "ours", "theirs"])
def test_a_nul_in_the_first_8000_bytes_of_any_side_makes_a_file_binary(which, offset, tmp_path):
    """Ours changes the first line and theirs the last, so as text they merge cleanly."""
    lines = [(b"one", b"end"), (b"ONE", b"end"), (b"one", b"END")]
    sides = [
        {b"f": with_byte(offset, b"\0" if side == which else b"z", *ends)}
        for side, ends in enumerate(lines)
    ]
    assert sides[which][b"f"].index(b"\0") == offset
    result = check_case_with_git(tmp_path, *sides)
    if offset == 7999:
        assert set(result.conflicts) == {b"f"}
        assert result.files[b"f"] == hash_object("blob", sides[1][b"f"]), "ours is kept"


@pytest.mark.parametrize("which", [0, 1], ids=["ours", "theirs"])
def test_an_add_add_with_one_binary_side_keeps_ours(which, tmp_path):
    sides = [{b"f": b"a\n"}, {b"f": b"a\n"}]
    sides[which] = {b"f": b"\0\n"}
    sides[1 - which] = {b"f": b"text\n"}
    result = check_case_with_git(tmp_path, {}, *sides)
    assert set(result.conflicts) == {b"f"} and list(result.opened) == [b"f"]


def test_a_merge_that_equals_one_side_lists_no_new_blob(tmp_path):
    """Theirs made one of our two changes, so the result is ours (or theirs, mirrored)."""
    one = numbered((1, b"both"))
    two = numbered((1, b"both"), (8, b"more"))
    for ours, theirs in ((two, one), (one, two)):
        folder = tmp_path / str(len(ours) - len(theirs))
        folder.mkdir()
        result = check_case_with_git(folder, {b"f": numbered()}, {b"f": ours}, {b"f": theirs})
        assert result.blobs == {} and list(result.opened) == [b"f"]


# --- a hash that names something else than a blob ----------------------------------------


def not_a_blob(repo, kind):
    """A commit, or a tree with one entry, in tgit's store."""
    blob = write_object(repo, "blob", b"x\n")
    tree = write_object(repo, "tree", b"100644 f\0" + bytes.fromhex(blob))
    if kind == "tree":
        return tree
    who = b"Ada <ada@example.com> 1700000000 +0000\n"
    data = b"tree %s\nauthor %scommitter %s\nm\n" % (tree.encode(), who, who)
    return write_object(repo, "commit", data)


@pytest.mark.parametrize("kind", ["commit", "tree"])
@pytest.mark.parametrize("which", [0, 1, 2], ids=["base", "ours", "theirs"])
def test_opening_an_object_that_is_no_blob_is_fatal(which, kind, tmp_path):
    repo = init(tmp_path)
    inputs = [stored(repo, {b"f": data}) for data in (b"o\n", b"a\n", b"b\n")]
    inputs[which][b"f"] = not_a_blob(repo, kind)
    merge = tgit_merge()
    with pytest.raises(TgitError):
        merge.merge_files(repo, *inputs, b"ours", b"theirs")


@pytest.mark.parametrize("kind", ["commit", "tree"])
def test_git_cannot_merge_an_object_that_is_no_blob_either(kind, git, scratch):
    """The oracle for the test above."""
    git("init", "-q", cwd=scratch)

    def write(type_, data):
        args = ("hash-object", "-w", "--literally", "-t", type_, "--stdin")
        return git(*args, input=data, cwd=scratch).decode().strip()

    def commit(oid, *parents):
        tree = write("tree", b"100644 f\0" + bytes.fromhex(oid))
        parents = [arg for parent in parents for arg in ("-p", parent)]
        return git("commit-tree", tree, *parents, "-m", "c", cwd=scratch).decode().strip()

    bad = write("tree", b"100644 f\0" + bytes.fromhex(write("blob", b"x\n")))
    if kind == "commit":
        bad = git("commit-tree", bad, "-m", "m", cwd=scratch).decode().strip()
    base = commit(write("blob", b"o\n"))
    sides = commit(bad, base), commit(write("blob", b"b\n"), base)
    result = git("merge-tree", "--write-tree", *sides, cwd=scratch, check=False)
    assert result.returncode == 128
    assert b"unable to read blob object" in result.stderr


# --- names that can't be in one folder ---------------------------------------------------

CLASHES = {
    "file-and-folder-added": ({}, {"a/x": b"1\n"}, {"a": b"2\n"}),
    "folder-and-file-added": ({}, {"a": b"1\n"}, {"a/deep/x": b"2\n"}),
    "modified-file-against-new-folder": ({"a": b"0\n"}, {"a/x": b"1\n"}, {"a": b"2\n"}),
    "new-folder-against-modified-file": ({"a": b"0\n"}, {"a": b"2\n"}, {"a/x": b"1\n"}),
    "case-of-two-files": ({}, {"Readme": b"1\n"}, {"README": b"2\n"}),
    "case-of-two-equal-files": ({}, {"Readme": b"1\n"}, {"README": b"1\n"}),
    "case-of-two-folders": ({}, {"Dir/x": b"1\n"}, {"dir/y": b"2\n"}),
    "case-of-file-and-folder": ({}, {"Name": b"1\n"}, {"name/y": b"2\n"}),
    "case-beyond-ascii": ({}, {"\u00c9t\u00e9": b"1\n"}, {"\u00e9t\u00e9": b"2\n"}),
    "case-against-a-modified-file": ({"a": b"0\n"}, {"A": b"0\n"}, {"a": b"2\n"}),
}


@pytest.mark.parametrize("name", CLASHES)
def test_names_that_cannot_share_a_folder_are_fatal(name, tmp_path):
    repo = init(tmp_path)
    inputs = [stored(repo, {p.encode(): d for p, d in side.items()}) for side in CLASHES[name]]
    merge = tgit_merge()
    with pytest.raises(TgitError):
        merge.merge_files(repo, *inputs, b"ours", b"theirs")


ALLOWED = {
    "file-becomes-folder-on-one-side": ({"a": b"0\n"}, {"a/x": b"1\n"}, {"a": b"0\n"}),
    "folder-becomes-file-on-one-side": ({"a/x": b"1\n"}, {"a/x": b"1\n"}, {"a": b"0\n"}),
    "case-renamed-on-one-side": ({"a": b"0\n"}, {"a": b"0\n"}, {"A": b"0\n"}),
}


@pytest.mark.parametrize("name", ALLOWED)
def test_a_name_that_changes_on_one_side_only_is_no_clash(name, tmp_path):
    base, ours, theirs = ({p.encode(): d for p, d in side.items()} for side in ALLOWED[name])
    result = check_case_with_git(tmp_path, base, ours, theirs)
    assert not result.conflicts


# --- it only reads, and only what it must ------------------------------------------------


def everything(folder):
    """Every file and folder below `folder`, with the files' content."""
    return {p: p.read_bytes() if p.is_file() else None for p in folder.rglob("*")}


def test_nothing_is_written_to_the_store_or_the_folder(tmp_path):
    repo = init(tmp_path)
    paths = {b"clean": "far", b"conflict": "near", b"bin": "binary"}
    inputs = [stored(repo, {p: FAMILIES[f][k] for p, f in paths.items()}) for k in "OAB"]
    for side, data in ((1, b"s\no\n"), (2, b"s\nt\n")):
        inputs[side][b"added"] = write_object(repo, "blob", data)
    before = everything(tmp_path)
    result = run(repo, *inputs)
    assert everything(tmp_path) == before
    assert len(result.blobs) == 3
    for oid in result.blobs:
        with pytest.raises(TgitError):
            read_object(repo, oid)


def test_untouched_and_one_sided_files_of_a_large_tree_are_never_opened(tmp_path):
    """None of these blobs is stored, so opening any of them raises."""
    base = {b"dir%d/f%d" % (i % 100, i): b"%d\n" % i for i in range(20_000)}
    ours, theirs = dict(base), dict(base)
    paths = list(base)
    ours[paths[0]] = b"ours only\n"
    theirs[paths[1]] = b"theirs only\n"
    ours[paths[2]] = theirs[paths[2]] = b"both the same\n"
    del ours[paths[3]]
    del theirs[paths[4]]
    del ours[paths[5]], theirs[paths[5]]
    ours[b"new/ours"] = theirs[b"new/theirs"] = b"new\n"
    ours[b"new/both"] = theirs[b"new/both"] = b"new in both\n"
    want = unstored(base)
    for i, side in ((0, ours), (1, theirs), (2, ours)):
        want[paths[i]] = hash_object("blob", side[paths[i]])
    for i in (3, 4, 5):
        del want[paths[i]]
    for path, side in ((b"new/ours", ours), (b"new/theirs", theirs), (b"new/both", ours)):
        want[path] = hash_object("blob", side[path])

    repo = init(tmp_path)
    inputs = [unstored(side) for side in (base, ours, theirs)]
    merge = tgit_merge()
    start = time.perf_counter()
    result = merge.merge_files(repo, *inputs, b"ours", b"theirs")
    assert time.perf_counter() - start < 10
    assert result.files == want
    assert (result.blobs, result.conflicts, list(result.opened)) == ({}, {}, [])
