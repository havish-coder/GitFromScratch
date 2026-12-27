"""M5: `forge.storage` (contract m5.md, section 4). Invariant: a branch only ever names a
commit whose whole history is stored; real Git checks it."""

import contextlib
import io
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_remote_refs import head_lock_held
from test_transfer import ABSENT, MAGIC, blob, files_of, limits_of, rev_list, snap

from forge import storage
from forge.storage import Rejected, Storage
from tgit import objects, refs, transfer
from tgit.repo import Busy, TgitError, init, locked

LINE = b'{"the": "JSON line before the stream"}\n'
EMPTY_STREAM = MAGIC + bytes(24)


class Stop(Exception):
    """Raised by a test, to see what is left behind."""


class Server:
    """Repo 1 and a client with c0 - c1 - c2, `side` off c0, and `alien` with no parent."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "data"
        self.storage = Storage(self.root)
        self.storage.create(1)
        self.dir = self.root / "repos" / "1"
        self.client = init(tmp_path / "client")
        self.c0 = self.commit(b"0\n")
        self.c1 = self.commit(b"1\n", self.c0)
        self.c2 = self.commit(b"2\n", self.c1)
        self.side = self.commit(b"side\n", self.c0)
        self.alien = self.commit(b"alien\n")

    def commit(self, text, *parents):
        return snap(self.client, {b"f": text}, *parents)

    def stream(self, new):
        """The whole history of `new`; nothing for a delete."""
        if new is None:
            return b""
        return b"".join(transfer.pack(self.client, transfer.missing(self.client, [new], [])))

    def push(self, branch, old, new, force=False, record=None, data=None):
        file = io.BytesIO(LINE + (self.stream(new) if data is None else data))
        file.seek(len(LINE))  # as the API leaves it
        record = Record(self, branch) if record is None else record
        self.storage.push(1, file, branch, old, new, force, record)
        return record

    def branches(self):
        told = self.storage.refs(1)
        assert told["head"] == "main"
        return told["branches"]


class Record:
    """The API layer's `record`: notes the branch on entry and on a clean exit."""

    def __init__(self, server, branch, fail=None):
        self.server, self.branch, self.fail = server, branch, fail
        self.entries, self.seen, self.error = 0, [], None

    def tip(self):
        return refs.branches(self.server.dir).get(self.branch)

    @contextlib.contextmanager
    def __call__(self, current):
        assert current == self.tip()
        self.entries += 1
        self.seen.append(self.tip())
        if self.fail == "entry":
            raise Stop
        try:
            yield
        except BaseException as error:
            self.error = error
            raise
        self.seen.append(self.tip())
        if self.fail == "exit":
            raise Stop


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


@pytest.fixture
def filled(server):
    """The server after main = c1 and feature = side were pushed."""
    server.push("main", None, server.c1)
    server.push("feature", None, server.side)
    return server


def outside_objects(folder):
    """Every file and folder but the object stores: branches, HEAD, stray locks."""
    return {k: v for k, v in files_of(folder).items() if "objects" not in k.split("/")}


def refused(server, top, error, branch, old, new, force=False, data=None):
    """The push raises `error`, `record` is never entered, nothing but objects changes."""
    before = outside_objects(top)
    record = Record(server, "main")  # "main": a bad `branch` must not reach a path
    with pytest.raises(error) as caught:
        server.push(branch, old, new, force, record, data)
    assert record.entries == 0
    assert outside_objects(top) == before
    return caught.value


def check_with_git(git, server, repo=None):
    """fsck passes, and Git finds under each branch what it finds in the client."""
    repo = repo or server.dir
    args = ("--git-dir", str(repo), "fsck", "--strict", "--no-dangling", "--no-progress")
    told = git(*args, cwd=repo.parent, check=False)
    assert (told.returncode, told.stdout) == (0, b""), told.stderr
    for tip in refs.branches(repo).values():
        assert rev_list(git, repo, [tip]) == rev_list(git, server.client, [tip])


# --- create ------------------------------------------------------------------------


def test_create_lays_out_repos_that_real_git_reads(server, git):
    (server.root / "repos" / "2").mkdir()  # an empty folder is accepted
    server.storage.create(2)
    for number in (1, 2):
        repo = server.root / "repos" / str(number)
        check_with_git(git, server, repo)
        args = ("--git-dir", str(repo), "symbolic-ref", "HEAD")
        assert git(*args, cwd=server.root) == b"refs/heads/main\n"
        assert server.storage.refs(number) == {"head": "main", "branches": {}}


@pytest.mark.parametrize("holds", ["an object", "a branch"])
def test_create_refuses_a_folder_that_holds_something(holds, server):
    if holds == "an object":
        blob(server.dir, b"kept\n")
    else:
        (server.dir / "refs" / "heads" / "old").write_bytes(server.c0.encode() + b"\n")
    before = files_of(server.root)
    with pytest.raises(TgitError):
        server.storage.create(1)
    assert files_of(server.root) == before


# --- push --------------------------------------------------------------------------

MOVES = {  # branch, old, new, force
    "new branch": ("topic/x", None, "c2", False),
    "fast-forward": ("main", "c1", "c2", False),
    "delete": ("feature", "side", None, False),
    "force": ("main", "c1", "side", True),
    "force to unrelated": ("main", "c1", "alien", True),
}


@pytest.mark.parametrize("case", MOVES)
def test_push_moves_the_branch_inside_record(case, filled, git):
    branch, old, new, force = MOVES[case]
    old, new = (name and getattr(filled, name) for name in (old, new))
    expected = dict(filled.branches())
    expected[branch] = new
    if new is None:
        del expected[branch]
    record = filled.push(branch, old, new, force)
    assert record.seen == [old, new]
    assert filled.branches() == expected
    check_with_git(git, filled)


def test_push_that_changes_nothing_is_accepted_and_not_recorded(filled):
    before = files_of(filled.root)
    assert filled.push("main", filled.c1, filled.c1, data=EMPTY_STREAM).entries == 0
    assert files_of(filled.root) == before


REFUSALS = {  # branch, old, new, force, reason
    "stale old": ("main", "c0", "c2", False, "fetch first"),
    "stale old, forced": ("main", "c0", "c2", True, "fetch first"),
    "old None, branch exists": ("main", None, "c2", False, "fetch first"),
    "old given, no branch": ("gone", "c1", "c2", False, "fetch first"),
    "delete a gone branch": ("gone", "c1", None, False, "fetch first"),
    "delete main, stale old": ("main", "c0", None, False, "fetch first"),
    "stale comes first": ("main", "c0", "alien", False, "fetch first"),
    "backwards": ("main", "c1", "c0", False, "non-fast-forward"),
    "diverged": ("main", "c1", "side", False, "non-fast-forward"),
    "unrelated": ("main", "c1", "alien", False, "non-fast-forward"),
    "delete main": ("main", "c1", None, False, "current branch"),
    "delete main, forced": ("main", "c1", None, True, "current branch"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_push_is_rejected_and_nothing_moves(case, filled):
    branch, old, new, force, reason = REFUSALS[case]
    old, new = (name and getattr(filled, name) for name in (old, new))
    assert refused(filled, filled.root, Rejected, branch, old, new, force).reason == reason


@pytest.mark.parametrize("damage", ["cut short", "flipped byte", "no stream", "gap", "delete+x"])
def test_push_refuses_a_damaged_stream(damage, filled):
    new = filled.commit(b"3\n", filled.c2)  # on c2, which the server doesn't have
    whole = filled.stream(filled.c2)
    branch, old, new, data = {
        "cut short": ("main", filled.c1, filled.c2, whole[:-1]),
        "flipped byte": ("main", filled.c1, filled.c2, whole[:40] + b"\0\0" + whole[42:]),
        "no stream": ("main", filled.c1, filled.c2, b""),
        "gap": ("main", filled.c1, new, b"".join(transfer.pack(filled.client, [new]))),
        "delete+x": ("feature", filled.side, None, EMPTY_STREAM),  # nothing may follow
    }[damage]
    refused(filled, filled.root, transfer.BadStream, branch, old, new, data=data)


@pytest.mark.parametrize("name", ["../x", "a..b", "HEAD", "x.lock", "main/x", "MAIN"])
def test_push_refuses_a_bad_or_clashing_branch_name(name, filled, tmp_path):
    refused(filled, tmp_path, TgitError, name, None, filled.c2)


# A client keeps origin/head in the same file as origin/HEAD, so a clone of it fails.
@pytest.mark.parametrize("name", ["head", "Head", "HEAD"])
def test_push_refuses_a_new_branch_named_head_before_receiving(name, filled):
    data = filled.stream(filled.c2)  # objects the server doesn't have
    before = files_of(filled.root)
    record = Record(filled, "main")
    with pytest.raises(storage.BadBranch):
        filled.push(name, None, filled.c2, record=record, data=data)
    assert record.entries == 0
    assert files_of(filled.root) == before


def test_a_branch_named_head_inside_a_folder_is_allowed(filled):
    filled.push("x/head", None, filled.c2)
    assert filled.branches()["x/head"] == filled.c2


def test_a_branch_named_head_that_is_already_there_can_be_moved_and_deleted(filled):
    refs.set_branch(filled.dir, "head", filled.c0)  # made before the rule
    filled.push("head", filled.c0, filled.c1)
    assert filled.branches()["head"] == filled.c1
    filled.push("head", filled.c1, None)
    assert "head" not in filled.branches()


def test_a_branch_name_of_200_characters_works(tmp_path_factory):
    server = Server(tmp_path_factory.mktemp("s"))  # a short folder: the path gets long
    name = "n" * 200
    assert storage.MAX_BRANCH == 200
    server.push(name, None, server.c0)
    assert server.branches() == {name: server.c0}


LONG_NAMES = {"201": "d/" + "n" * 199, "60,000": "n" * 60_000, "deep": "a/" * 32_000 + "a"}


@pytest.mark.parametrize("case", LONG_NAMES)
def test_a_longer_name_is_bad_before_anything_is_received(case, filled):
    data = filled.stream(filled.c2)  # objects the server doesn't have
    before = files_of(filled.root)
    record = Record(filled, "main")
    started = time.monotonic()
    with pytest.raises(storage.BadBranch):
        filled.push(LONG_NAMES[case], None, filled.c2, record=record, data=data)
    assert time.monotonic() - started < 1
    assert record.entries == 0
    assert files_of(filled.root) == before


def test_a_branch_whose_folder_holds_another_push_is_busy(filled, monkeypatch):
    monkeypatch.setattr(storage, "WAIT", 0.2)
    record = Record(filled, "a")
    with refs.hold_branch(filled.dir, "a/b"):  # its lock file is in the folder `a`
        with pytest.raises(refs.Busy):
            filled.push("a", None, filled.c1, record=record)
    assert record.entries == 0 or record.error is not None  # no row is kept
    assert "a" not in filled.branches()
    assert not (filled.dir / "refs" / "heads" / "a.lock").exists()


@pytest.mark.parametrize("mine, theirs", [("a", "a/b"), ("a/b", "a")])
def test_a_clash_that_appears_while_receiving_is_a_bad_branch(mine, theirs, filled, monkeypatch):
    real = transfer.receive

    def receive(repo, *args):
        number = real(repo, *args)
        refs.set_branch(repo, theirs, filled.c0)  # another push got there first
        return number

    monkeypatch.setattr(transfer, "receive", receive)
    record = Record(filled, mine)
    with pytest.raises(storage.BadBranch):
        filled.push(mine, None, filled.c1, record=record)
    assert record.entries == 0
    assert theirs in filled.branches() and mine not in filled.branches()


def test_a_push_beside_a_held_folder_of_another_case_is_refused(filled, monkeypatch):
    monkeypatch.setattr(storage, "WAIT", 0.2)
    heads = filled.dir / "refs" / "heads"
    record = Record(filled, "x/two")
    with refs.hold_branch(filled.dir, "X/one") as (_, move):
        with pytest.raises((storage.BadBranch, refs.Busy)):
            filled.push("x/two", None, filled.c1, record=record)
        assert record.entries == 0 or record.error is not None  # no row is kept
        assert sorted(p.name for p in (heads / "X").iterdir()) == ["one.lock"]
        move(filled.c0)
    assert sorted(filled.branches()) == ["X/one", "feature", "main"]
    assert sorted(p.name for p in (heads / "X").iterdir()) == ["one"]


@pytest.mark.parametrize("field", ["stream", "object", "total", "count"])
def test_push_applies_each_limit_of_the_contract(field, filled, monkeypatch):
    mib = 1024 * 1024
    assert storage.LIMITS == transfer.Limits(100 * mib, 50 * mib, 1024 * mib, 200_000)
    monkeypatch.setattr(storage, "LIMITS", limits_of(**{field: 1}))
    refused(filled, filled.root, transfer.TooLarge, "main", filled.c1, filled.c2)


# --- failures around the move -------------------------------------------------------


@pytest.mark.parametrize("fail", ["entry", "move", "exit"])
def test_a_failure_around_the_move_comes_through(fail, filled, monkeypatch):
    real = os.replace

    def replace(source, target, **kwargs):
        if Path(target).parts[-3:] == ("refs", "heads", "main"):
            raise Stop
        return real(source, target, **kwargs)

    before = outside_objects(filled.root)
    record = Record(filled, "main", fail)
    with monkeypatch.context() as patch:
        if fail == "move":
            patch.setattr(os, "replace", replace)
        with pytest.raises(Stop):
            filled.push("main", filled.c1, filled.c2, record=record)
    if fail == "exit":  # ADR-015: the branch counts
        assert filled.branches()["main"] == filled.c2
    else:
        assert outside_objects(filled.root) == before
        assert record.seen == [filled.c1]
        assert fail == "entry" or isinstance(record.error, Stop)  # `record` saw it
        filled.push("main", filled.c1, filled.c2)  # the lock is free


@pytest.mark.parametrize("case", ["fast-forward", "delete"])
def test_push_succeeds_while_another_program_holds_head_lock(case, filled, monkeypatch):
    branch, old, new, force = MOVES[case]
    old, new = (name and getattr(filled, name) for name in (old, new))
    record = Record(filled, branch)
    with head_lock_held(monkeypatch, filled.dir, seconds=1) as opened:
        filled.push(branch, old, new, force, record)
    assert opened and record.error is None
    assert record.seen == [old, new]  # left normally: the caller's row is committed
    assert filled.branches().get(branch) == new
    assert not list(filled.dir.rglob("*.lock"))


# --- pushes at the same time --------------------------------------------------------


def together(server, pushes):
    """Run the (branch, old, new) pushes at once; return (outcomes, record entries)."""
    streams = [server.stream(new) for _, _, new in pushes]  # built before the race
    records = [Record(server, branch) for branch, _, _ in pushes]
    outcomes = [None] * len(pushes)
    barrier = threading.Barrier(len(pushes))

    def run(n):
        branch, old, new = pushes[n]
        try:
            barrier.wait(10)
            server.push(branch, old, new, record=records[n], data=streams[n])
            outcomes[n] = "won"
        except Rejected as error:
            outcomes[n] = error.reason
        except refs.Busy:
            outcomes[n] = "busy"
        except BaseException as error:  # shown by the test, which would not see it
            outcomes[n] = repr(error)

    threads = [threading.Thread(target=run, args=(n,), daemon=True) for n in range(len(pushes))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return outcomes, [record.entries for record in records]


def test_of_eight_pushes_to_one_branch_exactly_one_wins(server, git):
    server.push("main", None, server.c0)
    tip, busy = server.c0, 0
    for turn in range(5):
        children = [server.commit(b"%d %d\n" % (turn, n), tip) for n in range(8)]
        outcomes, entries = together(server, [("main", tip, new) for new in children])
        assert outcomes.count("won") == 1, outcomes
        assert set(outcomes) <= {"won", "fetch first", "busy"}, outcomes
        busy += outcomes.count("busy")
        winner = outcomes.index("won")
        assert entries == [int(n == winner) for n in range(8)]
        tip = children[winner]
        assert server.branches() == {"main": tip}
    print(f"Busy came up {busy} times in 35 losing pushes")
    check_with_git(git, server)


def test_eight_new_branches_at_once_all_succeed(server, git):
    pushes = [(f"work/{n}", None, server.commit(b"%d\n" % n, server.c0)) for n in range(8)]
    outcomes, entries = together(server, pushes)
    assert outcomes == ["won"] * 8
    assert entries == [1] * 8
    assert server.branches() == {branch: new for branch, _, new in pushes}
    check_with_git(git, server)


def test_push_gives_up_with_busy_on_a_lock_held_too_long(filled, monkeypatch):
    assert storage.WAIT == 5
    monkeypatch.setattr(storage, "WAIT", 0.2)
    held, release = threading.Event(), threading.Event()

    def hold():
        with refs.hold_branch(filled.dir, "main"):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    record = Record(filled, "main")
    try:
        assert held.wait(10)
        started = time.monotonic()
        with pytest.raises(refs.Busy):
            filled.push("main", filled.c1, filled.c2, record=record)
        assert time.monotonic() - started < 3  # the patched wait, not the default 5
    finally:
        release.set()
        thread.join(10)
    assert record.entries == 0
    assert filled.branches()["main"] == filled.c1


def test_head_lock_held_too_long_is_busy_inside_record(filled, monkeypatch):
    monkeypatch.setattr(storage, "WAIT", 0.2)
    record = Record(filled, "main")
    with locked(filled.dir / "HEAD"):  # `move` takes it for a moment
        started = time.monotonic()
        with pytest.raises(refs.Busy):
            filled.push("main", filled.c1, filled.c2, record=record)
        assert time.monotonic() - started < 4.5  # it didn't wait the usual 5 seconds
    assert isinstance(record.error, refs.Busy)
    assert record.seen == [filled.c1]
    assert filled.branches()["main"] == filled.c1


# --- fetch --------------------------------------------------------------------------


FETCHES = [  # wants, haves
    (["c2"], []),
    (["c2", "side"], []),
    (["c1"], []),  # older than any tip, but main reaches it
    (["c2"], ["c0"]),
    (["c2", "side"], ["absent", "nope", "c1"]),
]


@pytest.mark.parametrize("wants, haves", FETCHES)
def test_fetch_sends_the_stream_of_what_is_missing(wants, haves, filled):
    filled.push("main", filled.c1, filled.c2)
    wants = [getattr(filled, name) for name in wants]
    unknown = {"absent": ABSENT, "nope": "nope"}
    haves = [unknown.get(name) or getattr(filled, name) for name in haves]
    got = filled.storage.fetch(1, wants, haves)
    assert iter(got) is got
    oids = transfer.missing(filled.dir, wants, haves)
    assert b"".join(got) == b"".join(transfer.pack(filled.dir, oids))


def test_fetch_reads_objects_only_as_the_answer_is_consumed(filled):
    got = filled.storage.fetch(1, [filled.c1], [])
    last = objects.hash_object("blob", b"1\n")
    (filled.dir / "objects" / last[:2] / last[2:]).unlink()
    with pytest.raises(TgitError):
        b"".join(got)


@pytest.mark.parametrize("want", ["absent", "leftover", "blob", "nope"])
def test_fetch_refuses_a_want_that_no_branch_reaches_before_answering(want, filled):
    filled.push("main", filled.c1, filled.c2)
    with pytest.raises(Rejected):  # its objects are stored before it is rejected
        filled.push("main", filled.c0, filled.alien)
    bad = {
        "absent": ABSENT,
        "leftover": filled.alien,
        "blob": objects.hash_object("blob", b"2\n"),
        "nope": "nope",
    }[want]
    for wants in ([bad], [filled.c2, bad]):
        with pytest.raises(Rejected) as caught:
            filled.storage.fetch(1, wants, [])  # not iterated
        assert caught.value.reason == "fetch first"


def test_a_fetched_stream_fills_an_empty_repo(filled, tmp_path, git):
    filled.push("main", filled.c1, filled.c2)
    target = init(tmp_path / "empty")
    wants = [filled.c2, filled.side]
    data = b"".join(filled.storage.fetch(1, wants, []))
    assert transfer.receive(target, io.BytesIO(data), wants, [], limits_of()) > 0
    for name, oid in (("main", filled.c2), ("feature", filled.side)):
        refs.set_branch(target, name, oid)
    check_with_git(git, filled, target)


# --- clean_up -----------------------------------------------------------------------


def files(folder):
    return {k: v for k, v in files_of(folder).items() if v is not None}


def test_clean_up_removes_only_what_a_crash_left(filled, tmp_path):
    filled.push("tmp_obj_branch", None, filled.c1)  # a real branch, not a temp file
    for name in ("unlock", "my.locker/x"):  # real branches too
        filled.push(name, None, filled.c1)
    filled.storage.create(2)
    (filled.root / "server.lock").write_bytes(b"")
    before = files(filled.root)
    left = [
        "repos/1/HEAD.lock",
        "repos/1/refs/heads/main.lock",
        "repos/1/refs/heads/deep/er/topic.lock",
        "repos/1/objects/ab/tmp_obj_abc123",
        "repos/2/refs/heads/main.lock",
        "repos/2/objects/cd/tmp_obj_zz",
    ]
    for name in left:
        path = filled.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"half")
    filled.storage.clean_up()
    Storage(tmp_path / "missing").clean_up()  # not even the root is there
    assert files(filled.root) == before
    filled.push("main", filled.c1, filled.c2)
    filled.push("deep", None, filled.c1)  # no empty folder deep/er is left in the way
    assert filled.branches()["main"] == filled.c2


# --- a server that dies in the middle of a push -------------------------------------

# argv: folder of storage.py, data folder, stream file, old, new, when to die.
CHILD = r"""
import contextlib, os, sys
from pathlib import Path
import forge
forge.__path__.append(sys.argv[1])
from forge.storage import Storage

root, stream, old, new, when = sys.argv[2:]
real, count = os.replace, 0

def replace(source, target, **kwargs):
    global count
    count += 1
    ref = "heads" in Path(target).parts
    if when == str(count) or (when == "before" and ref):
        os._exit(77)
    real(source, target, **kwargs)
    if when == "after" and ref:
        os._exit(77)

os.replace = replace
with open(stream, "rb") as file:
    Storage(root).push(1, file, "main", old, new, False, contextlib.nullcontext)
"""


# c2 is new to the server in three objects (blob, tree, commit), then the ref: 1 to 3 die
# at an object, "before" and "after" at the branch.
@pytest.mark.parametrize("when", ["1", "2", "3", "before", "after"])
def test_a_push_killed_at_any_point_leaves_no_gap(when, filled, tmp_path, git):
    old, new = filled.c1, filled.c2
    (tmp_path / "stream").write_bytes(filled.stream(new))
    args = [Path(storage.__file__).parent, filled.root, tmp_path / "stream", old, new, when]
    child = subprocess.run(
        [sys.executable, "-c", CHILD, *map(str, args)], capture_output=True, timeout=60
    )
    assert child.returncode == 77, child.stderr.decode(errors="replace")

    branches = refs.branches(filled.dir)
    assert branches == {"feature": filled.side, "main": new if when == "after" else old}
    for oid in transfer.reachable(filled.dir, branches.values()):
        objects.read_object(filled.dir, oid)

    Storage(filled.root).clean_up()
    if when == "after":
        assert refused(filled, filled.root, Rejected, "main", old, new).reason == "fetch first"
    else:
        filled.push("main", old, new)
    assert filled.branches()["main"] == new
    check_with_git(git, filled)


# --- holding several branches ---------------------------------------------------------


def test_hold_locks_every_branch_and_gives_its_commit(filled, monkeypatch):
    monkeypatch.setattr(storage, "WAIT", 0)
    with filled.storage.hold(1, "main", "feature", "not-there") as held:
        assert [held[name][0] for name in ("main", "feature", "not-there")] == [
            filled.c1, filled.side, None]
        for name, tip in [("main", filled.c1), ("feature", filled.side), ("not-there", None)]:
            with pytest.raises(Busy):
                filled.push(name, tip, filled.c2, force=True)
        held["main"][1](filled.side)
    assert filled.branches() == {"main": filled.side, "feature": filled.side}
    filled.push("feature", filled.side, filled.c2, force=True)  # both locks are free


def test_hold_frees_the_first_lock_if_the_second_is_not_to_be_had(filled, monkeypatch):
    monkeypatch.setattr(storage, "WAIT", 0)
    with filled.storage.hold(1, "feature"):
        with pytest.raises(Busy), filled.storage.hold(1, "main", "feature"):
            pass
        with filled.storage.hold(1, "main"):
            pass
    with pytest.raises(Busy), filled.storage.hold(1, "main", "main/below"):  # no room for it
        pass
    with filled.storage.hold(1, "main"):
        pass


def test_ids_are_the_repos_on_disk(filled):
    filled.storage.create(12)
    (filled.storage.root / "repos" / "notes").mkdir()
    assert sorted(filled.storage.ids()) == [1, 12]
