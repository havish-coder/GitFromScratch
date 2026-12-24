"""M2 piece 2: `tgit log [--oneline]`, byte for byte against `git log` on the same repo.

The commits are built here and stored by real Git, so these tests need neither `tgit add`
nor `tgit commit`.
"""

import hashlib
import os
import random
import subprocess
import sys
import tracemalloc

import pytest

from conftest import PINNED
from tgit.cli import main
from tgit.history import Commit, Person, parse_commit
from tgit.repo import TgitError

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
FORMATS = [(), ("--oneline",)]


@pytest.fixture(autouse=True)
def pinned_env(monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key)
    for key, value in PINNED.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def tgit(monkeypatch, capsysbinary):
    """Run tgit in-process: tgit(cwd, *args) -> (exit code, stdout, stderr)."""

    def run(cwd, *args):
        monkeypatch.chdir(cwd)
        capsysbinary.readouterr()
        try:
            code = main(list(args))
        except SystemExit as exc:
            code = exc.code
        out, err = capsysbinary.readouterr()
        return code or 0, out, err

    return run


def ours(git, scratch, *args, **kwargs):
    return git(
        "--no-optional-locks",
        "--git-dir=.tgit",
        f"--work-tree={scratch}",
        *args,
        cwd=scratch,
        **kwargs,
    )


@pytest.fixture
def repo(git, tgit, scratch):
    code, _, err = tgit(scratch, "init")
    assert code == 0, err
    assert ours(git, scratch, "mktree", input=b"").decode().strip() == EMPTY_TREE
    return scratch


def name_of(data):
    return hashlib.sha1(b"commit %d\0%s" % (len(data), data)).hexdigest()


def content(message, *parents, when=1700000000, zone="+0000", authored=None, extra=""):
    """Commit bytes. `when` is the committer's time; `authored` is "seconds zone"."""
    lines = f"tree {EMPTY_TREE}\n" + "".join(f"parent {p}\n" for p in parents)
    lines += f"author Ada Lovelace <ada@example.com> {authored or f'{when} {zone}'}\n"
    lines += f"committer Bob <bob@example.com> {when} {zone}\n{extra}"
    return f"{lines}\n{message}".encode()


def store(git, root, commits, literally=False):
    """Store all commits with one Git process."""
    folder = root.parent / "objects-in"
    folder.mkdir(exist_ok=True)
    paths = []
    for data in commits:
        path = folder / name_of(data)
        path.write_bytes(data)
        paths.append(path.as_posix())
    flags = ["--literally"] if literally else []
    args = ("hash-object", "-t", "commit", "-w", "--no-filters", *flags, "--stdin-paths")
    told = ours(git, root, *args, input=("\n".join(paths) + "\n").encode())
    assert told.decode().split() == [name_of(data) for data in commits]


def set_main(root, oid):
    (root / ".tgit" / "refs" / "heads" / "main").write_bytes(oid.encode() + b"\n")


def chain(*steps):
    """Commit bytes for a straight line; each step is content()'s keyword arguments."""
    commits = []
    for step in steps:
        parents = [name_of(commits[-1])] if commits else []
        commits.append(content(step.pop("message"), *parents, **step))
    return commits


def assert_same_log(git, tgit, root, cwd=None):
    for options in FORMATS:
        expected = ours(git, root, "log", *options)
        code, out, err = tgit(cwd or root, "log", *options)
        assert code == 0, err
        assert out == expected
        assert err == b""


# --- the text of each commit --------------------------------------------------

HISTORIES = {
    "plain": lambda: chain({"message": "first\n"}, {"message": "second\n"}),
    "messages": lambda: chain(
        {"message": "no newline at the end"},
        {"message": ""},
        {"message": "\n \n\n"},
        {"message": "\n\n  indented subject  \nsecond line\r\n\n\n\nbody \t\r\n\n\n"},
        {"message": "a\tb\n\n\tc\n1234567\td\nxx\t\te\n"},
        {"message": "é\tx\n日本\ty\n# hash\n"},
    ),
    "dates-and-zones": lambda: chain(
        {"message": "nine", "when": 1700000000, "zone": "+0530"},
        {"message": "single-digit day", "when": 1701600003, "zone": "-0330"},
        {"message": "far east", "when": 1704067199, "zone": "+1400"},
        {"message": "far west", "when": 1704067200, "zone": "-1200"},
        {"message": "leap", "when": 1709164800, "zone": "+0000"},
        {"message": "author differs", "when": 1800000000, "authored": "1000000000 +0545"},
    ),
    "extra-headers": lambda: chain(
        {"message": "signed\n", "extra": "gpgsig -----BEGIN-----\n \n abc\n -----END-----\n"},
        {"message": "child\n"},
    ),
}


@pytest.mark.parametrize("build", HISTORIES.values(), ids=HISTORIES.keys())
def test_log_prints_what_git_prints(build, repo, git, tgit):
    commits = build()
    store(git, repo, commits)
    set_main(repo, name_of(commits[-1]))
    assert_same_log(git, tgit, repo)


def test_log_shows_a_merge_and_both_sides(repo, git, tgit):
    base = content("base\n", when=1700000000)
    left = content("left\n", name_of(base), when=1700000300)
    right = content("right\n", name_of(base), when=1700000200)
    merge = content("merge\n", name_of(left), name_of(right), when=1700000400)
    store(git, repo, [base, left, right, merge])
    set_main(repo, name_of(merge))
    assert_same_log(git, tgit, repo)


def test_log_starts_at_a_detached_head_from_a_subfolder(repo, git, tgit):
    commits = chain({"message": "one"}, {"message": "two"}, {"message": "three"})
    store(git, repo, commits)
    set_main(repo, name_of(commits[-1]))
    (repo / ".tgit" / "HEAD").write_bytes(name_of(commits[1]).encode() + b"\n")
    (repo / "sub").mkdir()
    assert_same_log(git, tgit, repo, cwd=repo / "sub")


# --- order --------------------------------------------------------------------


def random_dag(seed, size=30):
    """Merges, equal committer dates and children older than their parents."""
    rng = random.Random(seed)
    commits, tips = [], []
    for number in range(size):
        count = min(len(commits), rng.choice([1, 1, 1, 2, 2, 3]))
        if number == size - 1:
            parents = list(tips)  # one last merge, so that everything is reachable
        else:
            parents = rng.sample([name_of(c) for c in commits], count) if count else []
        data = content(
            f"c{number}\n",
            *parents,
            when=1700000000 + rng.randrange(6) * 100,
            authored=f"{1600000000 + rng.randrange(10**8)} +0100",
        )
        commits.append(data)
        tips = [t for t in tips if t not in parents] + [name_of(data)]
    return commits


@pytest.mark.parametrize("seed", [1, 2])
def test_log_orders_a_random_dag_like_git(seed, repo, git, tgit):
    commits = random_dag(seed)
    store(git, repo, commits)
    set_main(repo, name_of(commits[-1]))
    assert_same_log(git, tgit, repo)


def test_log_walks_a_chain_longer_than_the_recursion_limit(repo, git, tgit):
    commits = chain(*[{"message": f"c{n}", "when": 1700000000 + n} for n in range(1100)])
    store(git, repo, commits)
    set_main(repo, name_of(commits[-1]))
    expected = ours(git, repo, "log", "--oneline")
    code, out, err = tgit(repo, "log", "--oneline")
    assert code == 0, err
    assert out == expected


def test_short_hashes_grow_when_seven_digits_are_not_unique(repo, git, tgit):
    seen, number = {}, 0
    while True:
        data = content(f"n{number}\n")
        prefix = name_of(data)[:7]
        if prefix in seen:
            break
        seen[prefix] = data
        number += 1
    store(git, repo, [seen[prefix], data])
    set_main(repo, name_of(data))
    expected = ours(git, repo, "log", "--oneline")
    assert len(expected.split()[0]) > 7
    assert_same_log(git, tgit, repo)


# --- failures -----------------------------------------------------------------


def test_log_of_an_unborn_branch_is_fatal(repo, git, tgit):
    told = ours(git, repo, "log", check=False)
    assert (told.returncode, told.stdout) == (128, b"")
    code, out, err = tgit(repo, "log")
    assert (code, out) == (128, b""), err
    assert err == told.stderr


@pytest.mark.parametrize("parent", ["1" * 40, "garbage"], ids=["missing", "garbage"])
def test_log_stops_at_a_broken_parent_where_git_does(parent, repo, git, tgit):
    bottom = content("bottom\n", parent, when=1700000000)
    middle = content("middle\n", name_of(bottom), when=1700000100)
    top = content("top\n", name_of(middle), when=1700000200)
    store(git, repo, [bottom, middle, top], literally=True)
    set_main(repo, name_of(top))
    for options in FORMATS:
        told = ours(git, repo, "log", *options, check=False)
        assert told.returncode == 128
        code, out, err = tgit(repo, "log", *options)
        assert (code, out) == (128, told.stdout), err
        assert err.startswith((b"fatal: ", b"error: ")) and b"fatal: " in err
        assert b"Traceback" not in err


def test_log_with_packed_refs_is_fatal(repo, git, tgit):
    """tgit rule."""
    commits = chain({"message": "one"})
    store(git, repo, commits)
    set_main(repo, name_of(commits[-1]))
    (repo / ".tgit" / "packed-refs").write_bytes(b"")
    code, out, err = tgit(repo, "log")
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: ")


# --- fixes after verification -------------------------------------------------

AUTHOR = "author Ada <ada@example.com> 1700000000 +0000\n"
COMMITTER = "committer Bob <bob@example.com> 1700000000 +0000\n"
TREE = f"tree {EMPTY_TREE}\n"

BAD_HEADERS = {
    "parent-after-author": TREE + AUTHOR + "parent {parent}\n" + COMMITTER,
    "tree-not-first": AUTHOR + TREE + COMMITTER,
    "tree-not-a-hash": "tree nope\n" + AUTHOR + COMMITTER,
    "two-authors": TREE + AUTHOR + AUTHOR + COMMITTER,
    "two-committers": TREE + AUTHOR + COMMITTER + COMMITTER,
}


@pytest.mark.parametrize("header", BAD_HEADERS.values(), ids=BAD_HEADERS.keys())
def test_log_refuses_a_commit_with_a_malformed_header(header, repo, git, tgit):
    """tgit rule."""
    parent = content("parent\n")
    bad = f"{header.format(parent=name_of(parent))}\nbad\n".encode()
    store(git, repo, [parent, bad], literally=True)
    set_main(repo, name_of(bad))
    code, out, err = tgit(repo, "log")
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: corrupt commit " + name_of(bad).encode()), err


def test_log_allows_extra_headers_after_the_committer(repo, git, tgit):
    signature = "gpgsig -----BEGIN-----\n author x\n parent y\n \n -----END-----\n"
    commits = chain({"message": "signed\n", "extra": signature + "mergetag z\n"})
    store(git, repo, commits)
    set_main(repo, name_of(commits[-1]))
    assert_same_log(git, tgit, repo)


def test_log_shows_the_last_supported_second_like_git(repo, git, tgit):
    commits = chain({"message": "far\n", "when": 32536850399, "zone": "+0000"})
    store(git, repo, commits)
    set_main(repo, name_of(commits[-1]))
    assert_same_log(git, tgit, repo)


@pytest.mark.parametrize(
    "authored", ["32536850399 +0100", "1700000000 -0001"], ids=["local-too-late", "zone-0001"]
)
def test_log_refuses_a_date_it_cannot_print_as_git_does(authored, repo, git, tgit):
    """tgit rule."""
    data = content("m\n", authored=authored)
    store(git, repo, [data], literally=True)
    set_main(repo, name_of(data))
    code, out, err = tgit(repo, "log")
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: unsupported date"), err


def test_log_stops_quietly_when_the_reader_closes_the_pipe(repo, git):
    commits = chain(*[{"message": f"c{n}\n" + "x" * 4000 + "\n"} for n in range(100)])
    store(git, repo, commits)  # far more output than a pipe buffers
    set_main(repo, name_of(commits[-1]))
    process = subprocess.Popen(
        [sys.executable, "-m", "tgit", "log"],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdout.readline().startswith(b"commit ")
        process.stdout.close()
        err = process.stderr.read()
        code = process.wait(timeout=30)
    finally:
        process.kill()
        process.stderr.close()
    assert err == b""
    assert code != 0


# --- the other headers: what is accepted --------------------------------------

OID = "a" * 40  # parse_commit only puts it in its error messages
PEOPLE = [
    Person("Ada <ada@example.com>", 1700000000, "+0000"),
    Person("Bob <bob@example.com>", 1700000000, "+0000"),
]
# Where the line under test goes among the other headers, which follow the committer.
PLACES = {"first": "{}\nx y\n", "last": "x y\n{}\n", "only": "{}\n"}


def parsed(others):
    return parse_commit(OID, f"{TREE}{AUTHOR}{COMMITTER}{others}\nm\n".encode())


@pytest.mark.parametrize("place", PLACES.values(), ids=PLACES.keys())
@pytest.mark.parametrize("key", ["tree", "parent", "author", "committer", "encoding"])
@pytest.mark.parametrize("value", [" v", ""], ids=["spaced", "bare"])
def test_parse_commit_refuses_a_reserved_key_among_the_other_headers(value, key, place):
    """tgit rule."""
    with pytest.raises(TgitError) as raised:
        parsed(place.format(key + value))
    if key == "encoding":
        assert str(raised.value) == f"unsupported commit {OID}: encoding header"
    else:
        assert str(raised.value) == f"corrupt commit {OID}"


@pytest.mark.parametrize(
    "others",
    [
        "authors x\n",
        "treeish\n",
        "encodings\n",
        " author x\n",
        " encoding x\n",
        "gpgsig a\n b\n \n c\n",
        "author\tx\n",  # only a space ends a key
        "encoding\r\n",
    ],
    ids=["authors", "treeish", "encodings", "continued-author", "continued-encoding",
         "gpgsig", "tab-after-author", "cr-after-encoding"],
)
def test_parse_commit_accepts_a_line_that_only_looks_reserved(others):
    """tgit rule."""
    assert parsed(others) == Commit(EMPTY_TREE, [], *PEOPLE, "m\n")


# --- memory: a few copies of the data, not an object for every line ------------

LINES = 500_000
PARENTS = 100_000


def peak_of_parsing(data):
    """(Commit, the most memory in bytes that parse_commit held at once)."""
    assert not tracemalloc.is_tracing()
    tracemalloc.start()
    try:
        commit = parse_commit(OID, data)
        return commit, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    "others, message",
    [("x\n" * LINES, "m\n"), (" x\n" * LINES, "m\n"), ("", "x\n" * LINES)],
    ids=["junk-headers", "continuation-lines", "message-lines"],
)
def test_parse_commit_memory_stays_a_few_times_the_data(others, message):
    data = f"{TREE}{AUTHOR}{COMMITTER}{others}\n{message}".encode()
    commit, peak = peak_of_parsing(data)
    assert commit == Commit(EMPTY_TREE, [], *PEOPLE, message)
    assert peak <= 6 * len(data) + 1_000_000, f"{peak / len(data):.0f} times the data"


def test_parse_commit_memory_per_parent_is_bounded():
    parent = "2" * 40
    data = f"{TREE}{f'parent {parent}{chr(10)}' * PARENTS}{AUTHOR}{COMMITTER}\nm\n".encode()
    commit, peak = peak_of_parsing(data)
    assert commit == Commit(EMPTY_TREE, [parent] * PARENTS, *PEOPLE, "m\n")
    # As above, plus room for each parent's kept 40-character string and its list slot.
    limit = 6 * len(data) + 1_000_000 + 120 * PARENTS
    assert peak <= limit, f"{peak / PARENTS:.0f} bytes per parent"
