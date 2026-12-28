"""M6: `forge.pulls`, comparing a source branch with main and merging it (m6.md, sections 4,
6 and 8).

Real Git is the answer key: `git merge-tree` says what conflicts, `git rev-list` how far
ahead and behind, `git merge-base` the base. Every repo is as our server has it: bare, with
loose objects and ref files.
"""

import random
import stat
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import run_git
from test_web_pages import commit
from test_web_read import build, random_history, rev
from tgit.repo import TgitError


def compare(repo, main, head):
    from forge import pulls

    return pulls.compare(repo, main, head)


def git_says(repo, main, head):
    """(merge, conflicts, ahead, behind, base) by real Git, without renames, as tgit merges."""
    bases = run_git("merge-base", "--all", main, head, cwd=repo, check=False).stdout.split()
    behind, ahead = run_git(
        "rev-list", "--left-right", "--count", f"{main}...{head}", cwd=repo).split()
    conflicts = []
    if ahead == b"0":
        merge = "nothing"
    elif len(bases) != 1:
        merge = "impossible"
    else:
        told = run_git(
            "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages",
            "-X", "no-renames", "-X", "diff-algorithm=myers", main, head, cwd=repo, check=False)
        assert told.returncode in (0, 1), told.stderr
        conflicts = [path.decode() for path in told.stdout.split(b"\0")[1:] if path]
        merge = "conflicts" if told.returncode else "clean"
    base = bases[0].decode() if len(bases) == 1 else None
    return merge, sorted(conflicts), int(ahead), int(behind), base


# --- one case after the other ------------------------------------------------------


def lines(**changes):
    """Twenty lines; lines(l3=b"x") has another line 3."""
    return b"".join(changes.get(f"l{n}", b"line %d" % n) + b"\n" for n in range(20))


F = {b"shop.py": lines(), b"other.py": b"1\n", b"d/in.py": lines(), b"bin": b"\0base"}
# name: (main's files, the source's files, what comes out, the paths in conflict)
CASES = {
    "only the source changed": (F, {**F, b"other.py": b"2\n"}, "clean", []),
    "two files": ({**F, b"other.py": b"2\n"}, {**F, b"shop.py": lines(l1=b"x")}, "clean", []),
    "one file, far apart": (
        {**F, b"shop.py": lines(l2=b"main")}, {**F, b"shop.py": lines(l15=b"source")},
        "clean", []),
    "the same line": (
        {**F, b"shop.py": lines(l5=b"main")}, {**F, b"shop.py": lines(l5=b"source")},
        "conflicts", ["shop.py"]),
    "touching lines": (
        {**F, b"shop.py": lines(l5=b"main")}, {**F, b"shop.py": lines(l6=b"source")},
        "conflicts", ["shop.py"]),
    "one line between them": (
        {**F, b"shop.py": lines(l5=b"main")}, {**F, b"shop.py": lines(l7=b"source")},
        "clean", []),
    "the same change": (
        {**F, b"shop.py": lines(l5=b"x")}, {**F, b"shop.py": lines(l5=b"x")}, "clean", []),
    "changed and deleted": (
        {**F, b"shop.py": lines(l5=b"main")}, {k: v for k, v in F.items() if k != b"shop.py"},
        "conflicts", ["shop.py"]),
    "both added it": (
        {**F, b"new": b"main\n"}, {**F, b"new": b"source\n"}, "conflicts", ["new"]),
    "binary": ({**F, b"bin": b"\0main"}, {**F, b"bin": b"\0source"}, "conflicts", ["bin"]),
    "several, sorted": (
        {**F, b"shop.py": lines(l5=b"m"), b"d/in.py": lines(l5=b"m"), b"Z\xc3\xa9": b"m\n"},
        {**F, b"shop.py": lines(l5=b"s"), b"d/in.py": lines(l5=b"s"), b"Z\xc3\xa9": b"s\n"},
        "conflicts", ["Z\u00e9", "d/in.py", "shop.py"]),
}


@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    """Every case in one repo: a base, then one commit on main and one on the source."""
    commits, branches = [("base", "", F)], {}
    for n, (main, source, _, _) in enumerate(CASES.values()):
        commits += [(f"m{n}", "base", main), (f"s{n}", "base", source)]
        branches |= {f"m{n}": f"m{n}", f"s{n}": f"s{n}"}
    return build(tmp_path_factory.mktemp("cases"), commits, branches)


@pytest.mark.parametrize("name", CASES)
def test_two_branches_from_one_base(cases, name):
    repo, oids = cases
    n = list(CASES).index(name)
    main, head = oids[f"m{n}"], oids[f"s{n}"]
    expected = (*CASES[name][2:], 1, 1, oids["base"])
    assert git_says(repo, main, head) == expected
    assert compare(repo, main, head) == expected


def test_the_fields_have_the_names_of_the_contract(cases):
    from forge import pulls

    repo, oids = cases
    assert pulls.Comparison._fields == ("merge", "conflicts", "ahead", "behind", "base")
    assert isinstance(compare(repo, oids["m0"], oids["s0"]), pulls.Comparison)


# --- the shape of the history -------------------------------------------------------


@pytest.fixture(scope="module")
def shapes(tmp_path_factory):
    r"""a - b - c - x        x merges s1 into c;  y merges c into s1: two bases for x and y
             \- s1 - s2       lone has a root of its own"""
    commits = [
        ("a", "", {b"f": b"1\n"}),
        ("b", "a", {b"f": b"2\n"}),
        ("c", "b", {b"f": b"2\n", b"c": b"c\n"}),
        ("s1", "b", {b"f": b"2\n", b"s": b"s\n"}),
        ("s2", "s1", {b"f": b"3\n", b"s": b"s\n"}),
        ("x", "c s1", {b"f": b"2\n", b"c": b"c\n", b"s": b"s\n"}),
        ("y", "s1 c", {b"f": b"9\n", b"c": b"c\n", b"s": b"s\n"}),
        ("lone", "", {b"f": b"1\n"}),
    ]
    return build(tmp_path_factory.mktemp("shapes"), commits, {n: n for n, _, _ in commits})


@pytest.mark.parametrize("main, head, merge, ahead, behind, base", [
    ("b", "s2", "clean", 2, 0, "b"),  # could be a fast-forward
    ("c", "s2", "clean", 2, 1, "b"),
    ("s2", "b", "nothing", 0, 2, "b"),  # main has all of it
    ("b", "b", "nothing", 0, 0, "b"),
    ("c", "y", "clean", 3 - 1, 0, "c"),  # the source has merged main
    ("x", "s2", "clean", 1, 2, "s1"),  # main has merged a part of the source
    ("x", "y", "impossible", 1, 1, None),  # two merge bases
    ("b", "lone", "impossible", 1, 2, None),  # no common history
])
def test_ahead_and_behind(shapes, main, head, merge, ahead, behind, base):
    repo, oids = shapes
    expected = (merge, [], ahead, behind, base and oids[base])
    assert git_says(repo, oids[main], oids[head]) == expected
    assert compare(repo, oids[main], oids[head]) == expected


def test_random_histories_match_git(tmp_path):
    commits, tips = [], {}
    for number in range(12):
        more, heads = random_history(random.Random(9000 + number), f"r{number}c")
        commits += more
        tips.update({f"r{number}-{n}": label for n, label in enumerate(heads)})
        tips[f"r{number}-old"] = more[len(more) // 2][0]
    repo, oids = build(tmp_path / "r", commits, tips)
    pairs = [
        (oids[a], oids[b]) for one, a in tips.items() for two, b in tips.items()
        if one.split("-")[0] == two.split("-")[0]
    ]
    with ThreadPoolExecutor(16) as pool:  # a git process is slow to start here
        told = list(pool.map(lambda pair: git_says(repo, *pair), pairs))
    assert {answer[0] for answer in told} == {"clean", "conflicts", "nothing"}
    for pair, expected in zip(pairs, told):
        assert compare(repo, *pair) == expected, pair


# --- what tgit can't merge ----------------------------------------------------------


@pytest.mark.parametrize("main, source", [
    ({b"Readme": b"1\n"}, {b"README": b"2\n"}),  # one file to Windows
    ({b"a": b"1\n"}, {b"a/b": b"2\n"}),  # a file and a folder
    ({}, {b"con.txt": b"1\n"}),  # a name Windows keeps for itself
    ({}, {b"x:y": b"1\n"}),
    ({}, {b"bad\xff": b"1\n"}),  # not UTF-8
])
def test_names_that_windows_cannot_hold_are_impossible(tmp_path, main, source):
    (tmp_path / "objects").mkdir()
    repo, keep = tmp_path, {b"f": b"1\n"}  # stored by tgit: Git refuses some of these names
    base = commit(repo, keep)
    ours = commit(repo, {**keep, **main}, base) if main else base
    theirs = commit(repo, {**keep, **source}, base)
    assert compare(repo, ours, theirs) == ("impossible", [], 1, 1 if main else 0, base)


@pytest.fixture(scope="module")
def sizes(tmp_path_factory):
    """`both` is changed on both sides: 100, 100 and 100 bytes. `one` only on the source."""
    def text(first):
        return first * 9 + b"\n" + b"0123456789" * 8 + b"\n" + b"last line"
    assert len(text(b"b")) == 100
    base = {b"both": text(b"b"), b"one": b"x\n"}
    return build(tmp_path_factory.mktemp("sizes"), [
        ("base", "", base), ("m", "base", {**base, b"both": text(b"m")}),
        ("s", "base", {b"both": text(b"b") + b"!", b"one": b"y" * 5000}),
    ], {"main": "m", "s": "s"})


def test_a_merge_that_reads_too_many_bytes_is_impossible(sizes, monkeypatch):
    from forge import pulls

    repo, oids = sizes
    assert pulls.MAX_MERGE == 20 * 1024 * 1024
    for limit, merge in [(301, "clean"), (300, "impossible")]:  # the source's is 101 long
        monkeypatch.setattr(pulls, "MAX_MERGE", limit)
        assert compare(repo, oids["m"], oids["s"]) == (merge, [], 1, 1, oids["base"])


def test_a_merge_with_too_many_changed_lines_is_impossible(tmp_path, monkeypatch):
    from forge import pulls

    assert pulls.MAX_CHANGED == 4000
    base = {name: lines() for name in (b"a", b"b")}
    main = {name: lines(l2=b"m") for name in base}  # a line out, a line in: 2 for each file
    source = {name: lines(l15=b"s", l17=b"s") for name in base}  # and 4 for each
    repo, oids = build(
        tmp_path / "r", [("base", "", base), ("m", "base", main), ("s", "base", source)],
        {"main": "m", "s": "s"})
    for limit, merge in [(12, "clean"), (11, "impossible")]:
        monkeypatch.setattr(pulls, "MAX_CHANGED", limit)
        assert compare(repo, oids["m"], oids["s"]).merge == merge


def test_a_file_made_to_be_slow_is_refused_before_it_is_merged(tmp_path, monkeypatch):
    """Few different lines, many times: with 10,000 of them a merge took 39 seconds."""
    from forge import pulls
    from tgit import diff

    rng = random.Random(1)
    sides = [b"".join(b"%d\n" % rng.randrange(50) for _ in range(1500)) for _ in range(3)]
    repo, oids = build(
        tmp_path / "r",
        [(label, parent, {b"f": data}) for label, parent, data in
         zip(["base", "m", "s"], ["", "base", "base"], sides)], {"main": "m", "s": "s"})
    monkeypatch.setattr(diff, "MAX_EDITS", 400)
    monkeypatch.setattr(pulls, "MAX_CHANGED", 400)
    monkeypatch.setattr(pulls, "merge_files", lambda *_: pytest.fail("it was merged"))
    assert compare(repo, oids["m"], oids["s"]).merge == "impossible"


# --- damage, and what it leaves behind ----------------------------------------------


def test_comparing_writes_nothing(cases):
    repo, oids = cases
    before = {path: path.stat().st_mtime_ns for path in repo.rglob("*")}
    for n in range(len(CASES)):
        compare(repo, oids[f"m{n}"], oids[f"s{n}"])
    assert {path: path.stat().st_mtime_ns for path in repo.rglob("*")} == before


@pytest.mark.parametrize("part", ["", "^{tree}", ":d", ":d/f"])
@pytest.mark.parametrize("how", ["gone", "cut"])
def test_damage_is_a_fault_and_not_impossible(tmp_path, part, how):
    base = {b"d/f": lines()}
    repo, oids = build(tmp_path / "r", [
        ("base", "", base), ("m", "base", {b"d/f": lines(l1=b"m")}),
        ("s", "base", {b"d/f": lines(l9=b"s")})], {"main": "m", "s": "s"})
    assert compare(repo, oids["m"], oids["s"]).merge == "clean"
    oid = rev(repo, oids["s"] + part)
    loose = repo / "objects" / oid[:2] / oid[2:]
    loose.chmod(stat.S_IWRITE)
    if how == "gone":
        loose.unlink()
    else:
        data = loose.read_bytes()
        loose.write_bytes(data[: len(data) - 6])
    with pytest.raises(TgitError):
        compare(repo, oids["m"], oids["s"])


# --- the merge commit ---------------------------------------------------------------


def merge_commit(repo, main, head, number=3, source="story-a", title="Story A", name="ada"):
    from forge import db, pulls

    return pulls.merge_commit(repo, main, head, number, source, title, db.User(7, name))


def git_makes(repo, main, head, message, name, seconds):
    """The hash of the same merge, made by real Git alone."""
    tree = run_git("merge-tree", "--write-tree", "-X", "no-renames",
                   "-X", "diff-algorithm=myers", main, head, cwd=repo).decode().split()[0]
    who = {f"GIT_{role}_{field}": value for role in ("AUTHOR", "COMMITTER") for field, value in [
        ("NAME", name), ("EMAIL", f"{name}@users.tinyforge.invalid"),
        ("DATE", f"{seconds} +0000")]}
    return run_git("commit-tree", tree, "-p", main, "-p", head, cwd=repo, env=who,
                   input=message.encode()).decode().strip()


def objects_of(repo):
    return {path for path in (repo / "objects").rglob("*") if path.is_file()}


CLEAN = [name for name, case in CASES.items() if case[2] == "clean"]


@pytest.mark.parametrize("name", CLEAN)
def test_the_merge_commit_is_the_one_git_makes(cases, name):
    repo, oids = cases
    n = list(CASES).index(name)
    main, head = oids[f"m{n}"], oids[f"s{n}"]
    before = int(time.time())
    made = merge_commit(repo, main, head)
    after = int(time.time())
    assert repo / "objects" / made[:2] / made[2:] in objects_of(repo)  # before Git makes it too
    seconds = int(run_git("show", "-s", "--format=%ct", made, cwd=repo))
    assert before <= seconds <= after
    message = "Merge pull request #3 from story-a\n\nStory A\n"
    assert git_makes(repo, main, head, message, "ada", seconds) == made


def test_all_it_needs_is_stored_and_git_finds_no_fault(tmp_path):
    main = {b"d/e/f": lines(l1=b"m"), b"g": b"g\n"}
    source = {b"d/e/f": lines(l15=b"s"), b"new/x": b"x\n"}
    repo, oids = build(
        tmp_path / "r",
        [("base", "", {b"d/e/f": lines()}), ("m", "base", main), ("s", "base", source)],
        {"main": "m", "s": "s"})
    branches = {path: path.read_bytes() for path in (repo / "refs").rglob("*") if path.is_file()}
    made = merge_commit(repo, oids["m"], oids["s"])
    assert {path: path.read_bytes() for path in branches} == branches, "it moves no branch"
    (repo / "refs" / "heads" / "main").write_bytes(made.encode() + b"\n")
    assert run_git("fsck", "--strict", "--full", cwd=repo) == b""
    assert run_git("show", f"{made}:d/e/f", cwd=repo) == lines(l1=b"m", l15=b"s")
    assert run_git("ls-tree", "-r", "--name-only", made, cwd=repo).split() == [
        b"d/e/f", b"g", b"new/x"]
    assert compare(repo, made, oids["s"]).merge == "nothing", "main has all of the source now"


def test_it_has_two_parents_also_where_a_fast_forward_would_do(shapes):
    repo, oids = shapes
    made = merge_commit(repo, oids["b"], oids["s2"])
    assert run_git("show", "-s", "--format=%P", made, cwd=repo).decode().split() == [
        oids["b"], oids["s2"]]
    assert rev(repo, made + "^{tree}") == rev(repo, oids["s2"] + "^{tree}")


@pytest.mark.parametrize("number, source, title, name", [
    (1, "feature/caf\u00e9", "Caf\u00e9 \U0001f600 100%", "bob-2"),
    (2_000_000_000, "#1", "# not a comment", "a.b_c"),
])
def test_the_message_and_the_person(shapes, number, source, title, name):
    repo, oids = shapes
    made = merge_commit(repo, oids["c"], oids["s2"], number, source, title, name)
    seconds = int(run_git("show", "-s", "--format=%ct", made, cwd=repo))
    message = f"Merge pull request #{number} from {source}\n\n{title}\n"
    assert git_makes(repo, oids["c"], oids["s2"], message, name, seconds) == made


def test_the_servers_own_git_settings_are_not_used(shapes, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "the server")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "server@example.com")
        monkeypatch.setenv(f"GIT_{role}_DATE", "1 +0530")
    repo, oids = shapes
    made = merge_commit(repo, oids["c"], oids["s2"])
    told = run_git("show", "-s", "--format=%an|%ae|%cn|%ce|%ad|%cd", "--date=format:%z", made,
                   cwd=repo).decode().strip()
    person = "ada|ada@users.tinyforge.invalid"
    assert told == f"{person}|{person}|+0000|+0000"
    assert int(run_git("show", "-s", "--format=%at", made, cwd=repo)) > 1_700_000_000


@pytest.mark.parametrize("main, head", [("s2", "b"), ("b", "b"), ("x", "y"), ("b", "lone")])
def test_what_cannot_be_merged_is_refused_and_nothing_is_stored(shapes, main, head):
    repo, oids = shapes
    before = objects_of(repo)
    with pytest.raises(TgitError):
        merge_commit(repo, oids[main], oids[head])
    assert objects_of(repo) == before


def test_conflicts_are_never_committed(cases):
    repo, oids = cases
    n = list(CASES).index("the same line")
    before = objects_of(repo)
    with pytest.raises(TgitError):
        merge_commit(repo, oids[f"m{n}"], oids[f"s{n}"])
    assert objects_of(repo) == before


def test_a_failure_halfway_leaves_no_commit(cases, monkeypatch):
    """The commit is stored last, so nothing ever names an object that isn't there."""
    from forge import pulls

    repo, oids = cases
    stored = []
    real = pulls.write_object

    def write(repo, kind, data):
        stored.append(kind)
        return real(repo, kind, data)

    monkeypatch.setattr(pulls, "write_object", write)
    monkeypatch.setattr(pulls, "write_tree", lambda *_: stored.append("trees") or 1 / 0)
    n = list(CASES).index("one file, far apart")
    with pytest.raises(ZeroDivisionError):
        merge_commit(repo, oids[f"m{n}"], oids[f"s{n}"])
    assert stored == ["blob", "trees"]


# --- the work of the search ----------------------------------------------------------


def repeated(tmp_path, names):
    """Each file is changed on both sides, in lines that repeat: about 135,000 steps of
    the search for one file."""
    rng = random.Random(1)
    sides = [b"".join(b"%d\n" % rng.randrange(20) for _ in range(300)) for _ in range(3)]
    return build(
        tmp_path / "r",
        [(label, parent, {name: data for name in names}) for label, parent, data in
         zip(["base", "m", "s"], ["", "base", "base"], sides)], {"main": "m", "s": "s"})


def test_a_merge_that_takes_too_much_work_is_impossible(tmp_path, monkeypatch):
    from forge import pulls

    repo, oids = repeated(tmp_path, [b"f"])
    assert compare(repo, oids["m"], oids["s"]).merge != "impossible"
    monkeypatch.setattr(pulls, "MAX_WORK", 1000, raising=False)
    monkeypatch.setattr(pulls, "merge_files", lambda *_: pytest.fail("it was merged"))
    assert compare(repo, oids["m"], oids["s"]).merge == "impossible"


def test_all_files_of_a_merge_share_the_work(tmp_path, monkeypatch):
    from forge import pulls

    one, one_oids = repeated(tmp_path / "one", [b"f"])
    two, two_oids = repeated(tmp_path / "two", [b"f", b"g"])
    monkeypatch.setattr(pulls, "MAX_WORK", 200_000, raising=False)
    assert compare(one, one_oids["m"], one_oids["s"]).merge != "impossible"
    assert compare(two, two_oids["m"], two_oids["s"]).merge == "impossible"


def test_a_normal_merge_needs_little_work(cases, monkeypatch):
    from forge import pulls

    assert pulls.MAX_WORK == 2_000_000
    monkeypatch.setattr(pulls, "MAX_WORK", 100)
    repo, oids = cases
    n = list(CASES).index("one file, far apart")
    assert compare(repo, oids[f"m{n}"], oids[f"s{n}"]).merge == "clean"
