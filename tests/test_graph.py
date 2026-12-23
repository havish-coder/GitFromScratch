"""M4: `log --graph [--oneline] [--all]` and `log --all`, byte for byte against `git log`.

Commits are written straight into .tgit; real Git reads them from there.
"""

import random
import re

import pytest

from test_log import EMPTY_TREE, content, name_of, ours, pinned_env, tgit  # noqa: F401
from tgit.objects import write_object

ONELINE = ("--graph", "--oneline")
EVERY_FORM = [ONELINE, ("--graph",), ("--all",), ("--all", "--oneline")]


@pytest.fixture
def repo(tgit, scratch):
    code, _, err = tgit(scratch, "init")
    assert code == 0, err
    assert write_object(scratch / ".tgit", "tree", b"") == EMPTY_TREE
    return scratch


def put_commit(root, data):
    assert write_object(root / ".tgit", "commit", data) == name_of(data)
    return name_of(data)


def build(root, spec):
    """{label: (parent labels, seconds)} in creation order -> {label: hash}."""
    oids = {}
    for label, (parents, when) in spec.items():
        data = content(f"{label}\n", *[oids[p] for p in parents], when=1700000000 + when)
        oids[label] = put_commit(root, data)
    return oids


def set_ref(root, name, oid):
    path = root / ".tgit" / "refs" / "heads" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(oid.encode() + b"\n")


def set_head(root, value):
    data = value if len(value) == 40 else f"ref: refs/heads/{value}"
    (root / ".tgit" / "HEAD").write_bytes(data.encode() + b"\n")


def assert_same(git, tgit, root, *options):
    expected = ours(git, root, "log", *options)
    code, out, err = tgit(root, "log", *options)
    assert code == 0, err
    assert err == b""
    assert out == expected, options
    return expected


# --- the samples of research section 9 -------------------------------------------


def shape(text):
    """"C=A,B" is commit C with those parents; dates rise in the order written."""
    spec = {}
    for number, word in enumerate(text.split()):
        label, _, parents = word.partition("=")
        spec[label] = (parents.split(",") if parents else [], number * 100)
    return spec


# name: (commits, branches, the drawing with hashes and trailing spaces removed)
SAMPLES = {
    "A-linear": ("A B=A C=B", {"main": "C"}, "* C\n* B\n* A"),
    "B-branch-and-merge": (
        "A B=A C=B S=A M=C,S T=M",
        {"main": "T"},
        "* T\n*   M\n|\\\n| * S\n* | C\n* | B\n|/\n* A",
    ),
    "C-two-merged-in-turn": (
        "A S1=A S2=S1 M1=A,S2 T1=A T2=T1 M2=M1,T2 N=M2",
        {"main": "N"},
        "* N\n*   M2\n|\\\n| * T2\n| * T1\n* |   M1\n|\\ \\\n| |/\n|/|\n| * S2\n| * S1\n|/\n* A",
    ),
    "D-main-moved": (
        "A B=A S1=A M1=B,S1 C=M1 T1=A M2=C,T1",
        {"main": "M2"},
        "*   M2\n|\\\n| * T1\n* | C\n* |   M1\n|\\ \\\n| * | S1\n| |/\n* / B\n|/\n* A",
    ),
    "E-criss-cross": (
        "A B=A C=A M1=B,C M2=C,B N=M1,M2",
        {"main": "N"},
        "*   N\n|\\\n| *   M2\n| |\\\n* | | M1\n|\\| |\n| |/\n|/|\n| * C\n* | B\n|/\n* A",
    ),
    "G-two-roots": (
        "A B=A X Y=X",
        {"main": "Y", "side": "B"},
        "* Y\n \\\n  * X\n* B\n* A",
    ),
    "H-first-parent-older": (
        "A B=A S1=A S2=S1 S3=S2 M=B,S3",
        {"main": "M"},
        "*   M\n|\\\n| * S3\n| * S2\n| * S1\n* | B\n|/\n* A",
    ),
    "I-two-tips": (
        "A S=A B=A C=B",
        {"main": "C", "side": "S"},
        "* C\n* B\n| * S\n|/\n* A",
    ),
}


@pytest.mark.parametrize("sample", SAMPLES.values(), ids=SAMPLES.keys())
def test_graph_draws_the_sample_as_git_does(sample, repo, git, tgit):
    text, branches, drawing = sample
    oids = build(repo, shape(text))
    for name, label in branches.items():
        set_ref(repo, name, oids[label])
    options = [*ONELINE, "--all"]
    expected = ours(git, repo, "log", *options).decode()
    plain = [re.sub("[0-9a-f]{7} ", "", line).rstrip() for line in expected.splitlines()]
    assert plain == drawing.split("\n")  # the commits have the intended shape
    assert_same(git, tgit, repo, *options)
    assert_same(git, tgit, repo, "--graph", "--all")
    if len(branches) == 1:
        assert_same(git, tgit, repo, *ONELINE)


MESSAGES = [
    "two line\nsubject\n\nbody line one\nbody line two\n\nanother paragraph\n",
    "\n\n  indented\ttab\t\n\n\n\nend\n\n\n",
    "é 日本, no newline",
    "",
]


@pytest.mark.parametrize("message", MESSAGES, ids=range(len(MESSAGES)))
def test_graph_puts_message_lines_beside_the_rows(message, repo, git, tgit):
    """A merge, a root and plain commits, all carrying the same kind of message."""
    spec = shape("A B=A S=A T=S M=B,T R N=M,R U=A")
    oids = {}
    for label, (parents, when) in spec.items():
        data = content(f"{message}\n{label}" if message else "",
                       *[oids[p] for p in parents], when=1700000000 + when)  # fmt: skip
        oids[label] = put_commit(repo, data)
    set_ref(repo, "main", oids["N"])
    set_ref(repo, "u", oids["U"])
    for options in (ONELINE, ("--graph",), ("--all", *ONELINE), ("--all", "--graph")):
        assert_same(git, tgit, repo, *options)


def test_a_merge_of_empty_messages_is_drawn_as_git_does(repo, git, tgit):
    a = put_commit(repo, content("", when=1700000000))
    b = put_commit(repo, content("", a, when=1700000100))
    s = put_commit(repo, content("", a, when=1700000200))
    set_ref(repo, "main", put_commit(repo, content("", b, s, when=1700000300)))
    for options in (ONELINE, ("--graph",)):
        assert_same(git, tgit, repo, *options)


# --- --all -----------------------------------------------------------------------


def test_all_takes_branches_in_name_order_then_a_detached_head(repo, git, tgit):
    """Equal dates: only the order of the tips decides what comes first."""
    base = put_commit(repo, content("base\n"))
    for name in ("a0", "Zeta", "a/x", "a-b", "é", "b"):
        set_ref(repo, name, put_commit(repo, content(f"on {name}\n", base)))
    head = put_commit(repo, content("only at HEAD\n", base))
    set_head(repo, head)
    for options in EVERY_FORM + [("--all", *ONELINE), ("--all", "--graph")]:
        out = assert_same(git, tgit, repo, *options)
    assert b"only at HEAD" in assert_same(git, tgit, repo, "--all", *ONELINE)


@pytest.mark.parametrize("head", ["main", "behind", "unborn", "detached"])
def test_all_from_any_head(head, repo, git, tgit):
    oids = build(repo, shape("A B=A C=B S=A"))
    set_ref(repo, "main", oids["C"])
    set_ref(repo, "behind", oids["A"])
    set_ref(repo, "side", oids["S"])
    set_head(repo, oids["B"] if head == "detached" else head)
    for options in (("--all",), ("--all", "--oneline"), ("--all", *ONELINE), ("--all", "--graph")):
        assert_same(git, tgit, repo, *options)


def test_dates_that_are_wrong_never_put_a_parent_first_in_the_graph(repo, git, tgit):
    spec = {
        "A": ([], 900),
        "B": (["A"], 100),
        "C": (["B"], 500),
        "S": (["A"], 500),
        "T": (["S"], 50),
        "M": (["C", "T"], 10),
        "U": (["B"], 500),
    }
    oids = build(repo, spec)
    set_ref(repo, "main", oids["M"])
    set_ref(repo, "u", oids["U"])
    for options in (ONELINE, ("--graph",), ("--all",), ("--all", "--oneline"),
                    ("--all", *ONELINE), ("--all", "--graph")):  # fmt: skip
        assert_same(git, tgit, repo, *options)


def test_graph_starts_at_head_only(repo, git, tgit):
    oids = build(repo, shape("A B=A S=A"))
    set_ref(repo, "main", oids["B"])
    set_ref(repo, "side", oids["S"])
    set_head(repo, "side")
    assert b" B" not in assert_same(git, tgit, repo, *ONELINE)


@pytest.mark.parametrize("options", [("--all",), ("--all", *ONELINE)], ids=" ".join)
def test_all_in_an_empty_repository_does_what_git_does(options, repo, git, tgit):
    theirs = ours(git, repo, "log", *options, check=False)
    code, out, err = tgit(repo, "log", *options)
    assert (code, out) == (theirs.returncode, theirs.stdout), err


def test_graph_of_an_unborn_branch_is_fatal(repo, git, tgit):
    theirs = ours(git, repo, "log", "--graph", check=False)
    assert theirs.returncode == 128
    code, out, err = tgit(repo, "log", "--graph")
    assert (code, out, err) == (128, b"", theirs.stderr)


# --- random histories ------------------------------------------------------------


def random_history(rng, root, group, size, start):
    """Commits with up to two parents, extra roots, and rising, tied or random dates.
    Returns their hashes and the hashes nobody has as a parent."""
    mode = rng.choice(["rising", "tied", "random"])
    oids, used = [], set()
    for i in range(size):
        if i == 0 or rng.random() < 0.08:
            parents = []
        else:
            low = 0 if rng.random() < 0.3 else max(0, i - 4)
            count = 2 if rng.random() < 0.35 else 1
            parents = rng.sample(range(low, i), min(count, i - low))
        when = {"rising": i, "tied": i // 4, "random": rng.randrange(10)}[mode]
        message = f"g{group}c{i}\n"
        if rng.random() < 0.15:
            message += "\nmore\n\nand more\n"
        data = content(message, *[oids[p] for p in parents], when=start + when * 10)
        oids.append(put_commit(root, data))
        used.update(parents)
    return oids, [oid for i, oid in enumerate(oids) if i not in used]


@pytest.mark.parametrize("seed", [0, 1, 3, 6])
def test_random_overlapping_histories_are_drawn_as_git_does(seed, repo, git, tgit):
    """Several histories with the same range of dates, so that they interleave."""
    rng = random.Random(seed)
    names = []
    for group in range(rng.randint(1, 4)):
        _, tips = random_history(rng, repo, group, rng.randint(4, 18), 1700000000)
        for tip in tips:
            names.append(f"b{rng.randrange(1000):03}-{len(names)}")
            set_ref(repo, names[-1], tip)
    set_head(repo, names[0])
    for options in (("--all", *ONELINE), ("--all", "--graph"), ("--all", "--oneline")):
        assert_same(git, tgit, repo, *options)


def test_many_small_histories_one_after_another(repo, git, tgit):
    """Each history has its own range of dates: 80 shapes in one drawing. The checks on
    Git's output make sure that the hard shapes are among them."""
    rng = random.Random(20261223)
    for group in range(80):
        _, tips = random_history(rng, repo, group, rng.randint(2, 14), 1700000000 + group * 1000)
        for number, tip in enumerate(tips):
            set_ref(repo, f"g{group:03}/t{number}", tip)
    set_head(repo, "g000/t0")
    out = assert_same(git, tgit, repo, "--all", *ONELINE)
    assert b"_" in out and b"\n  * " in out and b"|\\" in out and b"|/|" in out
    assert_same(git, tgit, repo, "--all", "--graph")


def test_graph_from_single_random_commits(repo, git, tgit):
    rng = random.Random(11)
    oids, _ = random_history(rng, repo, 0, 40, 1700000000)
    for number, oid in enumerate(rng.sample(oids, 12) + [oids[-1]]):
        set_head(repo, oid)
        assert_same(git, tgit, repo, *ONELINE)
        if number % 4 == 0:
            assert_same(git, tgit, repo, "--graph")


def test_graph_of_a_long_chain(repo, git, tgit):
    oid = put_commit(repo, content("c0\n"))
    for number in range(1, 1100):  # longer than the recursion limit
        oid = put_commit(repo, content(f"c{number}\n", oid, when=1700000000 + number))
    set_ref(repo, "main", oid)
    assert_same(git, tgit, repo, *ONELINE)


# --- more than two parents -------------------------------------------------------


@pytest.mark.parametrize(
    "options", [("--graph",), ONELINE, ("--all", *ONELINE)], ids=" ".join
)
def test_tgit_rule_graph_of_an_octopus_is_fatal_and_prints_nothing(options, repo, git, tgit):
    """The octopus is below several commits, none of which may be printed first."""
    oids = build(repo, shape("A B=A C=A D=A O=B,C,D E=O F=E G=F"))
    plain = build(repo, shape("A H=A I=H"))
    if "--all" in options:  # only another branch reaches the octopus
        set_ref(repo, "main", plain["I"])
        set_ref(repo, "other", oids["G"])
    else:
        set_ref(repo, "main", oids["G"])
    assert ours(git, repo, "log", *options)  # Git draws it
    code, out, err = tgit(repo, "log", *options)
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: "), err


def test_an_octopus_is_fine_without_graph(repo, git, tgit):
    oids = build(repo, shape("A B=A C=A D=A O=B,C,D"))
    set_ref(repo, "main", oids["O"])
    for options in ((), ("--oneline",), ("--all",), ("--all", "--oneline")):
        assert_same(git, tgit, repo, *options)


@pytest.mark.parametrize("options", [("--graph",), ("--all",)], ids=" ".join)
def test_a_broken_parent_is_fatal_without_a_traceback(options, repo, git, tgit):
    bad = put_commit(repo, content("child\n", "1" * 40))
    set_ref(repo, "main", bad)
    assert ours(git, repo, "log", *options, check=False).returncode == 128
    code, out, err = tgit(repo, "log", *options)
    assert code == 128 and err.startswith((b"fatal: ", b"error: ")), err
    assert b"Traceback" not in err
