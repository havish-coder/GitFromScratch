"""M4 piece 1: `tgit merge-base [--all] A B`, against `git merge-base` on the same repo.

A base is a commit reachable from both A and B that is not a parent of another such commit.
Dates only order the output.
"""

import random

import pytest

from test_log import chain, content, name_of, ours, repo, set_main, store, tgit  # noqa: F401
from test_log import pinned_env  # noqa: F401
from tgit import history

FLAGS = [(), ("--all",)]


def commit(message, *parents, when=1000):
    return content(f"{message}\n", *[name_of(p) for p in parents], when=when)


def committed(data):
    """The committer's seconds, read from the committer line alone."""
    line = data.split(b"\ncommitter ", 1)[1].split(b"\n", 1)[0]
    return int(line.split()[-2])


def git_says(git, root, *args):
    """(exit code, stdout) of real `git merge-base`."""
    told = ours(git, root, "merge-base", *args, check=False)
    return told.returncode, told.stdout


def assert_same(git, tgit, root, a, b, dates, cwd=None):
    """Compare both forms with Git. `dates` is {hash: committer seconds}. Returns the bases."""
    code, told = git_says(git, root, "--all", a, b)
    bases = told.decode().split()
    assert code == (0 if bases else 1)
    got_code, out, err = tgit(cwd or root, "merge-base", "--all", a, b)
    ordered = len({dates[oid] for oid in bases}) == len(bases)
    if ordered:
        assert (got_code, out) == (code, told), err
    else:  # Git does not promise an order for equal dates
        assert (got_code, sorted(out.splitlines())) == (code, sorted(told.splitlines())), err
        newest_first = [dates[line.decode()] for line in out.splitlines()]
        assert newest_first == sorted(newest_first, reverse=True)
    first = out.splitlines(keepends=True)[:1]
    one_code, one, err = tgit(cwd or root, "merge-base", a, b)
    assert (one_code, one) == (code, b"".join(first)), err
    if ordered:
        assert (one_code, one) == git_says(git, root, a, b)
    return bases


def check(git, tgit, root, commits, a, b):
    """Store `commits`, then compare both argument orders of a and b. Returns the bases."""
    store(git, root, commits)
    dates = {name_of(c): committed(c) for c in commits}
    bases = assert_same(git, tgit, root, name_of(a), name_of(b), dates)
    assert_same(git, tgit, root, name_of(b), name_of(a), dates)
    return bases


# --- small shapes --------------------------------------------------------------


@pytest.mark.parametrize("a, b", [(3, 3), (1, 3), (3, 1), (0, 3)])
def test_merge_base_on_a_line_is_the_older_commit(a, b, repo, git, tgit):
    commits = chain(*[{"message": f"c{n}", "when": 1000 + n} for n in range(4)])
    assert check(git, tgit, repo, commits, commits[a], commits[b]) == [name_of(commits[min(a, b)])]


def test_merge_base_of_a_fork_is_the_fork_point(repo, git, tgit):
    root = commit("root", when=900)
    fork = commit("fork", root)
    left = commit("left", fork, when=1100)
    right = commit("right", fork, when=1200)
    assert check(git, tgit, repo, [root, fork, left, right], left, right) == [name_of(fork)]


def test_merge_base_of_a_side_branch_and_its_merge_is_the_side_tip(repo, git, tgit):
    top = commit("top", when=900)
    main = commit("main", top, when=1100)
    side = commit("side", top, when=1000)
    merge = commit("merge", main, side, when=1200)
    assert check(git, tgit, repo, [top, main, side, merge], side, merge) == [name_of(side)]


@pytest.mark.parametrize(
    "x_when, y_when", [(200, 100), (100, 200), (100, 100)], ids=["x-newer", "y-newer", "tie"]
)
def test_merge_base_of_a_criss_cross_lists_both_newest_first(x_when, y_when, repo, git, tgit):
    top = commit("top", when=50)
    x = commit("x", top, when=x_when)
    y = commit("y", top, when=y_when)
    m1 = commit("m1", x, y)
    m2 = commit("m2", y, x)
    bases = check(git, tgit, repo, [top, x, y, m1, m2], m1, m2)
    assert set(bases) == {name_of(x), name_of(y)}
    if x_when != y_when:
        assert bases[0] == name_of(x if x_when > y_when else y)


def test_merge_base_ignores_dates_when_choosing_the_bases(repo, git, tgit):
    """P is newer than its child B, so a date-ordered walk meets P first."""
    p = commit("p", when=999)
    b = commit("b", p, when=100)
    one = commit("a", b, p)
    two = commit("b2", p, b)
    store(git, repo, [p, b, one, two])
    expected = (0, name_of(b).encode() + b"\n")
    for flags in FLAGS:
        assert git_says(git, repo, *flags, name_of(one), name_of(two)) == expected
        code, out, err = tgit(repo, "merge-base", *flags, name_of(one), name_of(two))
        assert (code, out) == expected, err


@pytest.mark.parametrize("flags", FLAGS, ids=["one", "all"])
def test_merge_base_of_unrelated_histories_prints_nothing_and_exits_1(flags, repo, git, tgit):
    one = chain({"message": "a0"}, {"message": "a1"})
    two = chain({"message": "b0"}, {"message": "b1"})
    store(git, repo, one + two)
    args = (*flags, name_of(one[-1]), name_of(two[-1]))
    assert git_says(git, repo, *args) == (1, b"")
    code, out, err = tgit(repo, "merge-base", *args)
    assert (code, out) == (1, b""), err


# --- names ---------------------------------------------------------------------


def forked_branches(git, root):
    """main and side fork after `fork`; HEAD is main."""
    fork = commit("fork")
    main = commit("main", fork, when=1100)
    side = commit("side", fork, when=1200)
    store(git, root, [fork, main, side])
    set_main(root, name_of(main))
    (root / ".tgit" / "refs" / "heads" / "side").write_bytes(name_of(side).encode() + b"\n")
    return fork, side


@pytest.mark.parametrize("names", ["branch", "head", "short-hash"])
def test_merge_base_accepts_names(names, repo, git, tgit):
    fork, side = forked_branches(git, repo)
    args = {
        "branch": ("main", "side"),
        "head": ("HEAD", "side"),
        "short-hash": (name_of(side)[:7], "main"),
    }[names]
    (repo / "sub").mkdir()
    expected = (0, name_of(fork).encode() + b"\n")
    for flags in FLAGS:
        assert git_says(git, repo, *flags, *args) == expected
        code, out, err = tgit(repo / "sub", "merge-base", *flags, *args)
        assert (code, out) == expected, err


@pytest.mark.parametrize(
    "args", [("main", "nope"), ("nope", "main"), ("main", "1" * 40)], ids=["b", "a", "missing"]
)
def test_merge_base_of_an_unknown_name_is_fatal(args, repo, git, tgit):
    forked_branches(git, repo)
    for flags in FLAGS:
        assert git_says(git, repo, *flags, *args) == (128, b"")
        code, out, err = tgit(repo, "merge-base", *flags, *args)
        assert (code, out) == (128, b""), err
        assert err.startswith(b"fatal:"), err
        assert b"Traceback" not in err


# --- random histories ----------------------------------------------------------


def random_history(seed, wide_dates, size=30):
    """Several roots; up to 3 parents from the last few commits; dates that ignore ancestry."""
    rng = random.Random(seed)
    commits = []
    for number in range(size):
        recent = [name_of(c) for c in commits[-rng.choice([6, 7]) :]]
        count = min(len(recent), rng.choices([0, 1, 2, 3], weights=[1, 5, 4, 2])[0])
        when = rng.randrange(1000, 10**9) if wide_dates else rng.choice([100, 200, 300])
        commits.append(content(f"c{number}\n", *rng.sample(recent, count), when=when))
    return commits, rng


@pytest.mark.parametrize(
    "seed, wide_dates",
    [(9, False), (19, False), (1, True), (27, True)],
    ids=["tied-9", "tied-19", "wide-1", "wide-27"],
)
def test_merge_base_matches_git_on_random_histories(seed, wide_dates, repo, git, tgit):
    commits, rng = random_history(seed, wide_dates)
    store(git, repo, commits)
    names = [name_of(c) for c in commits]
    dates = {name_of(c): committed(c) for c in commits}
    counts, ordered = [], 0
    for _ in range(8):  # later commits have more history
        a, b = rng.sample(names[10:], 2)
        bases = assert_same(git, tgit, repo, a, b, dates)
        counts.append(len(bases))
        ordered += len(bases) > 1 and len({dates[oid] for oid in bases}) == len(bases)
    assert 0 in counts, counts
    assert max(counts) > 1, counts
    if wide_dates:  # several bases, compared in order
        assert ordered, counts


# --- damaged history (tgit's own rule: all of both histories is read) ----------


def loose(root, oid):
    return root / ".tgit" / "objects" / oid[:2] / oid[2:]


@pytest.mark.parametrize("side", ["a", "b"])
@pytest.mark.parametrize("damage", ["missing", "garbage", "corrupt"])
def test_merge_base_refuses_any_unreadable_commit(damage, side, repo, git, tgit):
    """The damage is on one side only, below the base."""
    bad_parent = {"missing": "1" * 40, "garbage": "garbage"}.get(damage)
    old = content("old\n", when=10)
    if bad_parent:
        below = content("below\n", bad_parent, when=20)
    else:
        below = content("below\n", name_of(old), when=20)
    base = commit("base", when=500)
    tip = commit("tip", base, below, when=600)
    other = commit("other", base, when=700)
    store(git, repo, [old, below, base, tip, other], literally=True)
    if damage == "corrupt":
        path = loose(repo, name_of(old))
        path.chmod(0o644)
        path.write_bytes(b"not zlib")
    pair = (name_of(tip), name_of(other))
    for flags in FLAGS:
        code, out, err = tgit(repo, "merge-base", *flags, *(pair if side == "a" else pair[::-1]))
        assert (code, out) == (128, b""), err
        assert err.startswith(b"fatal:"), err
        assert b"Traceback" not in err


# --- depth ---------------------------------------------------------------------


def oid_of(number):
    return f"{number:040x}"


def test_merge_bases_walks_far_past_the_recursion_limit(monkeypatch, tmp_path):
    """Commit 0 is the root; odd and even numbers form two arms of 2,500 commits."""
    person = "Ada <ada@example.com>"
    parents = {oid_of(0): []}
    for number in range(1, 5001):
        parents[oid_of(number)] = [oid_of(max(number - 2, 0))]

    def read_commit(_, oid):
        when = history.Person(person, 1000 + int(oid, 16), "+0000")
        return history.Commit("0" * 40, parents[oid], when, when, "m\n")

    monkeypatch.setattr(history, "read_commit", read_commit)
    assert history.merge_bases(tmp_path, oid_of(5000), oid_of(4999)) == [oid_of(0)]
    assert history.merge_bases(tmp_path, oid_of(5000), oid_of(2)) == [oid_of(2)]
    assert history.merge_bases(tmp_path, oid_of(1), oid_of(5000)) == [oid_of(0)]
