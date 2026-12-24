"""M5: holding a branch, remote branches, and naming them (docs/contracts/m5.md, section 3).

Real Git reads what we write, and writes what we read. "tgit rule" marks the places where
the expectation is ours and not Git's.

The new names are only looked up inside the tests, so each test fails on its own.
"""

import contextlib
import ctypes
import os
import shutil
import threading
import time
from ctypes import wintypes
from pathlib import Path

import pytest

from test_refs import (  # noqa: F401
    Repo,
    ok,
    ours,
    pinned_env,
    template,
    text,
    tgit,
)
from tgit import objects, refs
from tgit import repo as repo_mod

BAD_NAMES = ["../x", "HEAD", "-x", "a..b", "x.lock", "con", "", "1" * 40, "remotes/o/x", "é" * 251]
# The second line: Git would read the name, or <name>/x, as something else.
BAD_REMOTES = ["../x", "", "a/b", "-x", "con", "HEAD",
               "head", "heads", "Refs", "tags", "remotes", "MERGE_HEAD"]  # fmt: skip


# --- helpers ------------------------------------------------------------------------


@pytest.fixture
def store(template, git, scratch):
    """Template repo: main = second (HEAD), other = first; second's parent is first."""
    shutil.copytree(template.dir, scratch / ".tgit")
    built = Repo(git, scratch)
    for field in ("blob", "tree", "first", "second"):
        setattr(built, field, getattr(template, field))
    return built


def snapshot(folder):
    """Every file (with its bytes) and every folder (None) below `folder`."""
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() if p.is_file() else None
        for p in folder.rglob("*")
    }


def locks(folder):
    return [p.name for p in folder.rglob("*.lock")]


def empty_folders(top):
    return [p for p in top.rglob("*") if p.is_dir() and not any(p.iterdir())]


def git_hash(store, name):
    return text(ours(store.git, store.root, "rev-parse", "--verify", name))


def on_disk(store, ref):
    """The hash in a ref file, where starting Git would add nothing."""
    return store.read(ref).decode().removesuffix("\n")


def put(dotgit, ref, data):
    """Write a ref file by hand: a 40-digit hash, or raw bytes."""
    path = dotgit / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode() + b"\n")


def symref(remote, name):
    return f"ref: refs/remotes/{remote}/{name}\n".encode()


def commit(dotgit, tree, parent, message):
    """Store a commit without starting a process (fast enough to do under a lock)."""
    who = "Ada <ada@example.com> 1700000000 +0000"
    lines = [f"tree {tree}", *([f"parent {parent}"] if parent else [])]
    lines += [f"author {who}", f"committer {who}", "", message, ""]
    return objects.write_object(dotgit, "commit", "\n".join(lines).encode())


def move_branch(dotgit, name, new, **kwargs):
    with refs.hold_branch(dotgit, name, **kwargs) as (_, move):
        move(new)


class Stop(Exception):
    """Raised inside a block, to see what is left behind."""


def start(job, errors):
    def run():
        try:
            job()
        except BaseException as error:  # handed to the test, which would not see it
            errors.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def finish(threads, timeout=60):  # long: a busy disk takes up to a second for a move
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    assert not any(thread.is_alive() for thread in threads), "a thread hangs"


# --- locked and Busy ----------------------------------------------------------------


def test_busy_is_a_tgit_error_and_refs_exports_it():
    assert issubclass(repo_mod.Busy, repo_mod.TgitError)
    assert refs.Busy is repo_mod.Busy


def test_locked_by_default_raises_busy_at_once_with_the_old_message(tmp_path):
    path, lock = tmp_path / "f", tmp_path / "f.lock"
    lock.write_bytes(b"theirs")
    with pytest.raises(repo_mod.Busy) as caught, repo_mod.locked(path):
        pass
    assert str(caught.value) == f"{lock} exists: delete it if no tgit or git is running"
    assert lock.read_bytes() == b"theirs" and not path.exists()


def test_locked_with_wait_gets_a_lock_that_is_released(tmp_path):
    path, lock = tmp_path / "f", tmp_path / "f.lock"
    lock.write_bytes(b"theirs")
    timer = threading.Timer(0.3, lock.unlink)
    began = time.monotonic()
    timer.start()
    try:
        with repo_mod.locked(path, wait=5) as replace:
            replace(b"mine")
    finally:
        timer.join()
    assert 0.25 <= time.monotonic() - began < 3
    assert path.read_bytes() == b"mine" and not lock.exists()


def test_locked_with_wait_gives_up_and_leaves_the_other_lock(tmp_path):
    lock = tmp_path / "f.lock"
    lock.write_bytes(b"theirs")
    began = time.monotonic()
    with pytest.raises(repo_mod.Busy), repo_mod.locked(tmp_path / "f", wait=0.5):
        pass
    assert 0.45 <= time.monotonic() - began < 3
    assert lock.read_bytes() == b"theirs"


# --- a lock file that another program holds open -------------------------------------
# Windows: a handle without FILE_SHARE_DELETE (virus scanner, indexer, editor) lets the
# file be read and written, but not removed or renamed.


def open_without_delete(path, share=3):
    """Open `path` as another program would (share 3: read and write, not delete; 0: no
    sharing at all). Returns close(), which may be called more than once."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create, close = kernel32.CreateFileW, kernel32.CloseHandle
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]  # fmt: skip
    close.argtypes = [wintypes.HANDLE]
    handle = create(str(path), 0x80000000, share, None, 3, 0, None)  # read, OPEN_EXISTING
    assert handle != wintypes.HANDLE(-1).value, ctypes.WinError(ctypes.get_last_error())
    handles = [handle]

    def release():
        with contextlib.suppress(IndexError):
            close(handles.pop())

    return release


def release_after(monkeypatch, lock, release, seconds):
    """Call `release` this long after tgit first tries to remove `lock`, however slow the
    machine is up to then. Returns the list that will hold the timer."""
    real, timers = os.unlink, []

    def unlink(path, *args, **kwargs):
        if not timers and Path(path) == lock:
            timers.append(threading.Timer(seconds, release))
            timers[0].start()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    return timers


@contextlib.contextmanager
def head_lock_held(monkeypatch, repo, seconds=None):
    """Another program opens HEAD.lock the moment a branch move has made it, and keeps it
    until `seconds` after tgit first tries to remove it, or (None) until this block ends."""
    real = refs.refuse_unfinished_switch  # `move` calls it while it holds HEAD.lock
    opened, timers = [], []

    def hooked(*args, **kwargs):
        if not opened:
            opened.append(open_without_delete(repo / "HEAD.lock"))
            if seconds is not None:
                timers.append(release_after(monkeypatch, repo / "HEAD.lock", opened[0], seconds))
        return real(*args, **kwargs)

    monkeypatch.setattr(refs, "refuse_unfinished_switch", hooked)
    try:
        yield opened
    finally:
        for started in timers:
            for timer in started:
                timer.join()
        for release in opened:
            release()


def test_unlock_wait_is_five_seconds():
    assert repo_mod.UNLOCK_WAIT == 5


def test_a_move_outlasts_a_program_that_holds_head_lock_for_a_second(store, monkeypatch):
    with head_lock_held(monkeypatch, store.dir, seconds=1) as opened:
        move_branch(store.dir, "main", store.first)
    assert opened and not locks(store.dir)
    assert on_disk(store, "refs/heads/main") == store.first
    move_branch(store.dir, "main", store.second)
    assert on_disk(store, "refs/heads/main") == store.second


def test_a_head_lock_held_too_long_is_left_and_the_move_still_succeeds(store, monkeypatch):
    monkeypatch.setattr(repo_mod, "UNLOCK_WAIT", 0.3, raising=False)
    lock = store.dir / "HEAD.lock"
    with head_lock_held(monkeypatch, store.dir) as opened:
        began = time.monotonic()
        move_branch(store.dir, "main", store.first)  # the work was done: no exception
        assert time.monotonic() - began < 4  # the patched wait, not the default 5
        assert opened and on_disk(store, "refs/heads/main") == store.first
        assert lock.exists()
        with pytest.raises(repo_mod.Busy) as caught, repo_mod.locked(store.dir / "HEAD"):
            pass
        assert str(lock) in str(caught.value)
    assert lock.exists()


@pytest.mark.parametrize("held", [0.3, None], ids=["for-a-moment", "too-long"])
def test_the_blocks_exception_wins_over_a_lock_that_cannot_be_removed(held, tmp_path, monkeypatch):
    monkeypatch.setattr(repo_mod, "UNLOCK_WAIT", 2 if held else 0.3, raising=False)
    path, lock = tmp_path / "f", tmp_path / "f.lock"
    release, timers = None, []
    try:
        with pytest.raises(Stop), repo_mod.locked(path):
            release = open_without_delete(lock)
            if held:
                timers = release_after(monkeypatch, lock, release, held)
            raise Stop
        assert lock.exists() is (held is None)  # a short hold is waited out
    finally:
        for timer in timers:
            timer.join()
        if release:
            release()
    assert not path.exists()


# --- hold_branch: move, create, delete ----------------------------------------------


def test_hold_branch_yields_the_hash_and_move_sets_it(store):
    with refs.hold_branch(store.dir, "main") as (current, move):
        assert current == store.second
        move(store.first)
    assert git_hash(store, "refs/heads/main") == store.first
    assert not locks(store.dir)


@pytest.mark.parametrize("name", ["new", "a/b/c"])
def test_hold_branch_creates_a_new_branch(name, store):
    with refs.hold_branch(store.dir, name) as (current, move):
        assert current is None
        move(store.first)
    assert on_disk(store, f"refs/heads/{name}") == store.first
    assert not locks(store.dir)


@pytest.mark.parametrize("raises", [False, True], ids=["ends", "raises"])
@pytest.mark.parametrize("name", ["main", "new", "a/b/c"])
def test_hold_branch_without_move_changes_nothing(name, raises, store):
    before = snapshot(store.dir)
    with contextlib.suppress(Stop), refs.hold_branch(store.dir, name):
        if raises:
            raise Stop
    assert snapshot(store.dir) == before  # no lock, no empty folder a or a/b


def test_hold_branch_lets_the_blocks_exception_through(store):
    with pytest.raises(Stop), refs.hold_branch(store.dir, "main"):
        raise Stop
    assert not locks(store.dir)


@pytest.mark.parametrize(
    "name, others, gone",
    [
        ("other", [], "other"),
        ("feat/x", [], "feat"),
        ("feat/x", ["feat/y"], "feat/x"),
        ("a/b/c", [], "a"),
        ("a/b/c", ["a/d"], "a/b"),
    ],
)
def test_move_none_deletes_the_branch_and_its_empty_folders(name, others, gone, store):
    for branch in (name, *others):
        store.ref(branch, store.first)
    with refs.hold_branch(store.dir, name) as (current, move):
        assert current == store.first
        move(None)
    heads = store.dir / "refs" / "heads"
    assert not (heads / gone).exists()
    assert not (heads / name).exists()
    for other in others:
        assert on_disk(store, f"refs/heads/{other}") == store.first
    assert not locks(store.dir)


def test_deleting_the_last_branches_keeps_refs_heads(store):
    for name in ("other", "main"):
        move_branch(store.dir, name, None)
    assert snapshot(store.dir / "refs" / "heads") == {}
    assert (store.dir / "refs" / "heads").is_dir()


# --- hold_branch: refusals ----------------------------------------------------------


@pytest.mark.parametrize("name", BAD_NAMES)
def test_hold_branch_refuses_a_bad_name_before_touching_anything(name, store):
    before = snapshot(store.root)
    with pytest.raises(repo_mod.TgitError):
        move_branch(store.dir, name, store.first)
    assert snapshot(store.root) == before


@pytest.mark.parametrize(
    "existing, name",
    [("main", "main/x"), ("feat/x", "feat"), ("main", "Main"), ("feat/x", "Feat/y")],
)
def test_hold_branch_refuses_a_name_with_no_room(existing, name, store):
    if existing != "main":
        store.ref(existing, store.first)
    before = snapshot(store.dir)
    with pytest.raises(repo_mod.TgitError):
        move_branch(store.dir, name, store.first)
    assert snapshot(store.dir) == before


@pytest.mark.parametrize("name", ["main", "a/b"])
@pytest.mark.parametrize("what", ["unknown", "blob", "text"])
def test_move_refuses_what_is_not_a_stored_commit(what, name, store):
    new = {"unknown": "1" * 40, "blob": store.blob, "text": "../x"}[what]
    before = snapshot(store.dir)
    with pytest.raises(repo_mod.TgitError):
        move_branch(store.dir, name, new)
    assert snapshot(store.dir) == before


# --- hold_branch: two holders -------------------------------------------------------


def test_a_second_holder_of_the_same_branch_is_busy(store):
    with refs.hold_branch(store.dir, "main") as (_, move):
        with pytest.raises(repo_mod.Busy), refs.hold_branch(store.dir, "main"):
            pass
        move(store.first)  # the first holder is not disturbed
    assert on_disk(store, "refs/heads/main") == store.first
    assert not locks(store.dir)


def test_holding_one_branch_does_not_block_another(store):
    with refs.hold_branch(store.dir, "main") as (_, move_main):
        move_branch(store.dir, "other", store.second)
        move_main(store.first)
    assert on_disk(store, "refs/heads/other") == store.second
    assert on_disk(store, "refs/heads/main") == store.first


def test_hold_branch_leaves_another_programs_lock_alone(store):
    lock = store.dir / "refs" / "heads" / "main.lock"
    lock.write_bytes(b"theirs")
    before = snapshot(store.dir)
    with pytest.raises(repo_mod.Busy), refs.hold_branch(store.dir, "main", wait=0.3):
        pass
    assert snapshot(store.dir) == before


def test_a_waiting_holder_sees_the_new_hash(store):
    waiting, seen, errors = threading.Event(), [], []

    def second():
        waiting.set()
        with refs.hold_branch(store.dir, "main", wait=5) as (current, _):
            seen.append(current)

    with refs.hold_branch(store.dir, "main") as (_, move):
        thread = start(second, errors)
        assert waiting.wait(5)
        time.sleep(0.2)
        assert seen == []
        move(store.first)
    finish([thread])
    assert errors == [] and seen == [store.first]


def test_eight_threads_lose_no_update(store):
    made, errors, gate = [], [], threading.Barrier(8, timeout=5)

    def worker(number):
        def job():
            gate.wait()
            for turn in range(3):
                with refs.hold_branch(store.dir, "main", wait=60) as (current, move):
                    new = commit(store.dir, store.tree, current, f"{number}.{turn}")
                    move(new)
                    made.append(new)

        return job

    finish([start(worker(number), errors) for number in range(8)])
    assert errors == []
    history = text(ours(store.git, store.root, "rev-list", "main")).split()
    assert len(made) == 24 and len(history) == 2 + 24
    assert set(made) <= set(history)
    assert not locks(store.dir)


def assert_not_both(store):
    heads = store.dir / "refs" / "heads"
    assert not ((heads / "x").is_file() and (heads / "x" / "y").is_file())
    assert not locks(store.dir)
    assert not empty_folders(heads)


@pytest.mark.parametrize("outer, inner", [("x", "x/y"), ("x/y", "x")])
@pytest.mark.parametrize("first_to_move", ["outer", "inner"])
def test_x_and_x_y_held_together_never_both_exist(outer, inner, first_to_move, store):
    """One thread, so the order is certain. Either block or move may refuse."""
    with contextlib.suppress(repo_mod.TgitError):
        with refs.hold_branch(store.dir, outer) as (_, move_outer):
            with contextlib.suppress(repo_mod.TgitError):
                with refs.hold_branch(store.dir, inner) as (_, move_inner):
                    moves = [move_outer, move_inner]
                    if first_to_move == "inner":
                        moves.reverse()
                    for move in moves:
                        with contextlib.suppress(repo_mod.TgitError):
                            move(store.first)
    assert_not_both(store)


def test_two_threads_creating_x_and_x_y_at_once(store):
    for _ in range(20):
        errors, gate = [], threading.Barrier(2, timeout=5)

        def creator(name):
            def job():
                gate.wait()
                move_branch(store.dir, name, store.first, wait=2)

            return job

        finish([start(creator(name), errors) for name in ("x", "x/y")])
        assert all(isinstance(error, repo_mod.TgitError) for error in errors), errors
        assert_not_both(store)
        made = store.dir / "refs" / "heads" / "x"
        if made.is_dir():
            shutil.rmtree(made)
        else:
            made.unlink(missing_ok=True)


CASE_PAIRS = [("X/one", "x/two"), ("x/two", "X/one"), ("X/y/one", "x/y/two"),
              ("x/y/two", "X/y/one"), ("a/B/one", "a/b/two")]  # fmt: skip


@pytest.mark.parametrize("first_to_move", [0, 1], ids=["outer-moves", "inner-moves"])
@pytest.mark.parametrize("outer, inner", CASE_PAIRS)
def test_folders_differing_only_in_case_held_together(outer, inner, first_to_move, store):
    """tgit rule. One thread, so the order is certain. The inner may be refused at entry
    or at its move."""
    heads = store.dir / "refs" / "heads"
    moved, refused = [], {}

    def refuse(name, error):
        other = outer if name == inner else inner
        refused[name] = (error, other in moved)

    def attempt(name, move):
        try:
            move(store.first)
        except repo_mod.TgitError as error:
            refuse(name, error)
        else:
            moved.append(name)

    with refs.hold_branch(store.dir, outer) as (_, move_outer):
        entered = False
        try:
            with refs.hold_branch(store.dir, inner) as (_, move_inner):
                entered = True
                moves = [(outer, move_outer), (inner, move_inner)]
                if first_to_move == 1:
                    moves.reverse()
                for name, move in moves:
                    attempt(name, move)
        except repo_mod.TgitError as error:
            if entered:
                raise
            refuse(inner, error)
            attempt(outer, move_outer)

    listed = refs.branches(store.dir)
    assert sorted(set(listed) - {"main", "other"}) == sorted(moved)  # spelled as asked
    assert len(moved) == 1 and len(refused) == 1, (moved, refused)
    assert listed[moved[0]] == store.first
    assert on_disk(store, f"refs/heads/{moved[0]}") == store.first
    ((error, other_exists),) = refused.values()
    if other_exists:  # the real clash
        assert not isinstance(error, repo_mod.Busy) and "case" in str(error), error
    else:  # only the other's empty folder is spelled wrongly: trying again can work
        assert isinstance(error, repo_mod.Busy), error
    assert not locks(store.dir)
    assert not empty_folders(heads)


# --- hold_branch: what a merge left behind ------------------------------------------


def merge_files(store, theirs):
    put(store.dir, "MERGE_HEAD", theirs)
    put(store.dir, "MERGE_MSG", b"Merge branch 'other'\n")


def merge_left(store):
    return [name for name in ("MERGE_HEAD", "MERGE_MSG") if (store.dir / name).exists()]


def test_move_on_heads_branch_first_removes_a_finished_merge(store):
    merge_files(store, store.first)  # already a parent of HEAD's commit: that merge is over
    # After this move it is no parent any more, so removing it late would be too late.
    move_branch(store.dir, "main", store.first)
    assert merge_left(store) == []
    assert on_disk(store, "refs/heads/main") == store.first


def test_move_on_another_branch_keeps_the_merge_files(store):
    merge_files(store, store.first)
    move_branch(store.dir, "other", store.second)
    assert merge_left(store) == ["MERGE_HEAD", "MERGE_MSG"]


def test_move_never_removes_a_merge_in_progress(store):
    side = commit(store.dir, store.tree, store.first, "side")
    merge_files(store, side)  # not a parent of main's commit
    move_branch(store.dir, "main", store.first)
    assert merge_left(store) == ["MERGE_HEAD", "MERGE_MSG"]
    assert on_disk(store, "refs/heads/main") == store.first


def test_move_is_refused_while_another_command_holds_head(store):
    """Otherwise that command could start a merge while move removes an old one."""
    merge_files(store, store.first)
    with refs.hold_branch(store.dir, "main") as (_, move):
        put(store.dir, "HEAD.lock", b"theirs")
        with pytest.raises(repo_mod.Busy):
            move(store.first)
    assert merge_left(store) == ["MERGE_HEAD", "MERGE_MSG"]
    assert on_disk(store, "refs/heads/main") == store.second


def test_move_is_refused_after_a_switch_that_stopped_halfway(store):
    put(store.dir, "SWITCHING", b"other\n")
    with pytest.raises(repo_mod.TgitError, match="stopped halfway"):
        move_branch(store.dir, "other", store.second)
    assert on_disk(store, "refs/heads/other") == store.first


def test_deleting_what_is_not_there_does_nothing_even_beside_a_new_a_b(store):
    with refs.hold_branch(store.dir, "a") as (_, move), refs.hold_branch(store.dir, "a/b"):
        move(None)  # `a` is a folder now, held by the other
    assert not (store.dir / "refs" / "heads" / "a").exists()


def test_the_longest_name_that_windows_can_lock_is_accepted(store):
    move_branch(store.dir, "é" * 250, store.first)
    assert refs.branches(store.dir)["é" * 250] == store.first


# --- hold_branch: a bare layout, as on the server -----------------------------------


def test_hold_branch_works_on_a_bare_layout(tmp_path, git):
    bare = tmp_path / "bare"
    (bare / "objects").mkdir(parents=True)
    (bare / "refs" / "heads").mkdir(parents=True)
    (bare / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    tree = objects.write_object(bare, "tree", b"")
    one = commit(bare, tree, None, "one")
    two = commit(bare, tree, one, "two")

    move_branch(bare, "topic/a", one)  # main doesn't exist yet
    move_branch(bare, "topic/a", two)
    assert text(git("--git-dir", str(bare), "rev-parse", "topic/a", cwd=tmp_path)) == two
    move_branch(bare, "topic/a", None)
    with refs.hold_branch(bare, "main") as (current, move):
        assert current is None
        move(one)

    listed = git("--git-dir", str(bare), "for-each-ref", "--format=%(refname)", cwd=tmp_path)
    assert listed.split() == [b"refs/heads/main"]
    assert sorted(p.name for p in bare.iterdir()) == ["HEAD", "objects", "refs"]
    assert not (bare / "refs" / "heads" / "topic").exists()


# --- remote branches: round trip through real Git -----------------------------------


def git_lists(store, remote):
    out = ours(store.git, store.root, "for-each-ref", "--format=%(refname) %(objectname)",
               f"refs/remotes/{remote}")  # fmt: skip
    prefix = f"refs/remotes/{remote}/"
    pairs = [line.split() for line in text(out).splitlines()]
    return {ref.removeprefix(prefix): oid for ref, oid in pairs if ref != prefix + "HEAD"}


def test_git_reads_the_remote_branches_tgit_writes(store):
    wanted = {"Zeta": store.first, "feat/x": store.second, "main": store.first}
    for name, oid in reversed(wanted.items()):
        refs.set_remote_branch(store.dir, "origin", name, oid)
    refs.set_remote_head(store.dir, "origin", "main")
    assert git_lists(store, "origin") == wanted
    head = ours(store.git, store.root, "symbolic-ref", "refs/remotes/origin/HEAD")
    assert text(head) == "refs/remotes/origin/main"
    assert (store.dir / "refs/remotes/origin/HEAD").read_bytes() == symref("origin", "main")
    assert list(refs.remote_branches(store.dir, "origin").items()) == list(wanted.items())
    assert refs.remote_head(store.dir, "origin") == "main"
    assert not locks(store.dir)


def test_tgit_reads_the_remote_branches_a_real_fetch_wrote(store, git, tmp_path):
    source = tmp_path / "source.git"
    shutil.copytree(store.dir, source)
    newer = commit(source, store.tree, store.second, "newer")  # an object we lack
    for name in ("feat/x", "Zeta"):
        put(source, f"refs/heads/{name}", newer)
    ours(
        git, store.root,
        "-c", "fetch.unpackLimit=100000", "-c", "gc.auto=0",
        "-c", "maintenance.auto=false", "-c", "core.logAllRefUpdates=false",
        "fetch", str(source), "+refs/heads/*:refs/remotes/origin/*",
    )  # fmt: skip
    ours(git, store.root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    assert not (store.dir / "packed-refs").exists()
    wanted = git_lists(store, "origin")
    assert wanted == {"Zeta": newer, "feat/x": newer, "main": store.second, "other": store.first}

    assert list(refs.remote_branches(store.dir, "origin").items()) == list(wanted.items())
    assert refs.remote_head(store.dir, "origin") == "main"


def test_remote_branches_of_a_remote_without_a_folder(store):
    assert refs.remote_branches(store.dir, "origin") == {}


def test_remote_branches_leaves_out_head_and_lock_files(store):
    put(store.dir, "refs/remotes/origin/main", store.first)
    put(store.dir, "refs/remotes/origin/HEAD", symref("origin", "main"))
    put(store.dir, "refs/remotes/origin/new.lock", b"half")
    put(store.dir, "refs/remotes/origin/feat/x.lock", b"")
    put(store.dir, "refs/remotes/backup/other", store.second)
    assert refs.remote_branches(store.dir, "origin") == {"main": store.first}


@pytest.mark.parametrize("path", ["refs/remotes/origin/bad", "packed-refs"])
def test_remote_branches_refuses_garbage_and_packed_refs(path, store):
    put(store.dir, "refs/remotes/origin/main", store.first)
    put(store.dir, path, b"garbage\n")
    with pytest.raises(repo_mod.TgitError):
        refs.remote_branches(store.dir, "origin")


# --- listing while the branches change ----------------------------------------------


def test_a_branch_file_that_becomes_a_folder_during_the_listing_is_read_again(store, monkeypatch):
    heads = store.dir / "refs" / "heads"
    store.ref("a", store.first)
    real, swapped = os.walk, []

    def walk(top, *args, **kwargs):
        for entry in real(top, *args, **kwargs):
            if not swapped and Path(entry[0]) == heads:  # listed, not yet read
                swapped.append(True)
                (heads / "a").unlink()
                put(store.dir, "refs/heads/a/b", store.first)
            yield entry

    monkeypatch.setattr(os, "walk", walk)
    began = time.monotonic()
    listed = refs.branches(store.dir)
    took = time.monotonic() - began
    assert swapped
    assert listed == {"a/b": store.first, "main": store.second, "other": store.first}
    assert took < 0.4  # not after half a second of waiting on a "denied" folder


def test_a_branch_file_that_is_really_denied_is_still_reported_in_use(store):
    release = open_without_delete(store.dir / "refs" / "heads" / "other", share=0)
    try:
        with pytest.raises(repo_mod.TgitError, match="in use by another program"):
            refs.branches(store.dir)
    finally:
        release()


# --- remote branches: set -----------------------------------------------------------


def test_set_remote_branch_moves_forwards_and_backwards(store):
    for oid in (store.first, store.second, store.first):
        refs.set_remote_branch(store.dir, "origin", "main", oid)
        assert on_disk(store, "refs/remotes/origin/main") == oid


@pytest.mark.parametrize("name", [*BAD_NAMES, "head", "Head/x", "HEAD/x"])
def test_set_remote_branch_refuses_a_bad_name(name, store):
    before = snapshot(store.root)
    with pytest.raises(repo_mod.TgitError):
        refs.set_remote_branch(store.dir, "origin", name, store.first)
    assert snapshot(store.root) == before


NO_ROOM = [("main", "Main"), ("feat/b", "Feat/a"), ("x", "x/y"), ("x/y", "x")]


@pytest.mark.parametrize("existing, name", NO_ROOM)
def test_set_remote_branch_refuses_a_name_with_no_room(existing, name, store):
    put(store.dir, f"refs/remotes/origin/{existing}", store.first)
    before = snapshot(store.dir)
    with pytest.raises(repo_mod.TgitError):
        refs.set_remote_branch(store.dir, "origin", name, store.second)
    assert snapshot(store.dir) == before


@pytest.mark.parametrize("existing, name", NO_ROOM)
def test_the_same_names_are_fine_under_another_remote(existing, name, store):
    put(store.dir, f"refs/remotes/origin/{existing}", store.first)
    refs.set_remote_branch(store.dir, "backup", name, store.second)
    assert on_disk(store, f"refs/remotes/backup/{name}") == store.second


@pytest.mark.parametrize("name", ["Main", "main/x"])
def test_local_branches_do_not_limit_remote_names(name, store):
    refs.set_remote_branch(store.dir, "origin", name, store.first)
    assert on_disk(store, f"refs/remotes/origin/{name}") == store.first


# --- remote names -------------------------------------------------------------------

REMOTE_CALLS = {
    "remote_branches": lambda d, r, oid: refs.remote_branches(d, r),
    "set_remote_branch": lambda d, r, oid: refs.set_remote_branch(d, r, "main", oid),
    "drop_remote_branch": lambda d, r, oid: refs.drop_remote_branch(d, r, "main"),
    "remote_head": lambda d, r, oid: refs.remote_head(d, r),
    "set_remote_head": lambda d, r, oid: refs.set_remote_head(d, r, "main"),
}


@pytest.mark.parametrize("call", REMOTE_CALLS)
def test_a_bad_remote_name_is_refused_before_any_path(call, store):
    before = snapshot(store.root)
    for remote in BAD_REMOTES:
        try:
            REMOTE_CALLS[call](store.dir, remote, store.first)
        except repo_mod.TgitError:
            pass
        else:
            pytest.fail(f"remote name {remote!r} was accepted")
        assert snapshot(store.root) == before, remote


# --- remote branches: drop ----------------------------------------------------------


def test_drop_removes_the_file_and_empty_folders_only(store):
    for name in ("feat/deep/x", "main"):
        put(store.dir, f"refs/remotes/origin/{name}", store.first)
    put(store.dir, "refs/remotes/origin/HEAD", symref("origin", "main"))
    refs.drop_remote_branch(store.dir, "origin", "feat/deep/x")
    assert not (store.dir / "refs/remotes/origin/feat").exists()
    assert git_lists(store, "origin") == {"main": store.first}
    refs.drop_remote_branch(store.dir, "origin", "main")
    assert (store.dir / "refs/remotes/origin/HEAD").read_bytes() == symref("origin", "main")
    assert git_lists(store, "origin") == {}
    assert not locks(store.dir)


def test_drop_keeps_a_neighbour_in_the_same_folder(store):
    for name in ("feat/x", "feat/y"):
        put(store.dir, f"refs/remotes/origin/{name}", store.first)
    refs.drop_remote_branch(store.dir, "origin", "feat/x")
    assert git_lists(store, "origin") == {"feat/y": store.first}


@pytest.mark.parametrize(
    "remote, name",
    [("origin", "gone"), ("origin", "Main"), ("origin", "feat"), ("origin", "no/such"),
     ("nobody", "main")],
)  # fmt: skip
def test_drop_of_a_name_that_is_not_there_changes_nothing(remote, name, store):
    put(store.dir, "refs/remotes/origin/main", store.first)
    put(store.dir, "refs/remotes/origin/feat/x", store.first)
    before = snapshot(store.dir)
    refs.drop_remote_branch(store.dir, remote, name)
    assert snapshot(store.dir) == before


@pytest.mark.parametrize("name", [*BAD_NAMES, "head", "../../heads/main"])
def test_drop_of_a_bad_name_removes_nothing(name, store):
    """tgit rule: refusing and doing nothing are both fine, deleting is not."""
    put(store.dir, "refs/remotes/origin/HEAD", symref("origin", "main"))
    put(store.dir, "refs/remotes/origin/main", store.first)
    drop = refs.drop_remote_branch  # looked up outside the suppress
    before = snapshot(store.root)
    with contextlib.suppress(repo_mod.TgitError):
        drop(store.dir, "origin", name)
    assert snapshot(store.root) == before


def test_after_dropping_x_y_the_name_x_is_free(store):
    refs.set_remote_branch(store.dir, "origin", "x/y", store.first)
    refs.drop_remote_branch(store.dir, "origin", "x/y")
    refs.set_remote_branch(store.dir, "origin", "x", store.second)
    assert git_lists(store, "origin") == {"x": store.second}


# --- remote HEAD --------------------------------------------------------------------


def test_remote_head_is_none_without_the_file(store):
    assert refs.remote_head(store.dir, "origin") is None
    put(store.dir, "refs/remotes/origin/main", store.first)
    assert refs.remote_head(store.dir, "origin") is None


def test_remote_head_may_name_a_branch_that_is_gone(store):
    put(store.dir, "refs/remotes/origin/HEAD", symref("origin", "feat/gone"))
    assert refs.remote_head(store.dir, "origin") == "feat/gone"


@pytest.mark.parametrize(
    "data",
    [
        b"garbage\n",
        b"",
        b"1" * 40 + b"\n",
        b"ref: refs/heads/main\n",
        symref("backup", "main"),
        symref("origin", "../../heads/main"),
        symref("origin", ""),
    ],
    ids=["garbage", "empty", "hash", "local", "other-remote", "dotdot", "no-name"],
)
def test_remote_head_refuses_a_bad_file(data, store):
    put(store.dir, "refs/remotes/origin/HEAD", data)
    with pytest.raises(repo_mod.TgitError):
        refs.remote_head(store.dir, "origin")


@pytest.mark.parametrize("name", [*BAD_NAMES, "head", "Head/x"])
def test_set_remote_head_refuses_a_bad_name(name, store):
    before = snapshot(store.root)
    with pytest.raises(repo_mod.TgitError):
        refs.set_remote_head(store.dir, "origin", name)
    assert snapshot(store.root) == before


def test_remote_functions_never_change_local_branches_head_or_index(store):
    put(store.dir, "index", b"not really an index")

    def local():
        heads = snapshot(store.dir / "refs" / "heads")
        return heads, store.read("HEAD"), store.read("index")

    before = local()
    refs.set_remote_branch(store.dir, "origin", "main", store.first)
    refs.set_remote_branch(store.dir, "origin", "topic", store.first)
    refs.set_remote_head(store.dir, "origin", "topic")
    refs.remote_branches(store.dir, "origin")
    refs.remote_head(store.dir, "origin")
    refs.drop_remote_branch(store.dir, "origin", "main")
    refs.drop_remote_branch(store.dir, "origin", "topic")
    assert local() == before


# --- resolve ------------------------------------------------------------------------


@pytest.fixture
def cloned(store):
    """Beside main = second and other = first: origin/main = first, origin/feat/x = third,
    and origin's HEAD names main. Written by hand, so only `resolve` is under test."""
    store.third = commit(store.dir, store.tree, store.second, "third")
    put(store.dir, "refs/remotes/origin/main", store.first)
    put(store.dir, "refs/remotes/origin/feat/x", store.third)
    put(store.dir, "refs/remotes/origin/HEAD", symref("origin", "main"))
    return store


@pytest.mark.parametrize(
    "written, wanted",
    [("origin/main", "first"), ("origin/feat/x", "third"), ("origin", "first"),
     ("origin/HEAD", "first"), ("main", "second"), ("HEAD", "second")],
)  # fmt: skip
def test_resolve_matches_git(written, wanted, cloned):
    assert git_hash(cloned, written) == getattr(cloned, wanted)
    assert refs.resolve(cloned.dir, written) == getattr(cloned, wanted)


@pytest.mark.parametrize("branch", ["origin/main", "origin", "origin/feat/x"])
def test_a_local_branch_wins_over_the_remote(branch, cloned):
    cloned.ref(branch, cloned.second)
    assert git_hash(cloned, branch) == cloned.second
    assert refs.resolve(cloned.dir, branch) == cloned.second


@pytest.mark.parametrize("written", ["origin/main", "origin", "origin/feat/x"])
def test_merge_base_takes_remote_names(written, cloned, tgit):
    wanted = ours(cloned.git, cloned.root, "merge-base", written, "main")
    assert ok(tgit(cloned.root, "merge-base", written, "main")) == wanted


def test_hashes_still_name_commits_beside_remotes(cloned):
    for written in (cloned.second, cloned.second[:8], cloned.second.upper()):
        assert refs.resolve(cloned.dir, written) == cloned.second


def test_a_remote_named_like_the_start_of_a_hash_is_ambiguous(cloned):
    """tgit rule, as with branches today."""
    name = cloned.second[:7]
    put(cloned.dir, f"refs/remotes/{name}/main", cloned.first)
    put(cloned.dir, f"refs/remotes/{name}/HEAD", symref(name, "main"))
    with pytest.raises(repo_mod.TgitError, match="ambiguous"):
        refs.resolve(cloned.dir, name)


@pytest.mark.parametrize(
    "written", ["Origin/main", "origin/MAIN", "ORIGIN", "Origin", "origin/head", "origin/Feat/x"]
)
def test_resolve_wants_the_exact_spelling(written, cloned):
    """tgit rule: Windows would find the file."""
    with pytest.raises(repo_mod.TgitError, match="not a valid object name"):
        refs.resolve(cloned.dir, written)


@pytest.mark.parametrize("written", ["origin", "origin/HEAD"])
@pytest.mark.parametrize("head", [None, "gone"], ids=["no-HEAD", "HEAD-to-a-gone-branch"])
def test_resolve_refuses_a_remote_without_a_usable_head(head, written, cloned):
    path = cloned.dir / "refs" / "remotes" / "origin" / "HEAD"
    if head is None:
        path.unlink()
    else:
        path.write_bytes(symref("origin", head))
    assert ours(cloned.git, cloned.root, "rev-parse", "--verify", written, check=False).returncode
    with pytest.raises(repo_mod.TgitError):
        refs.resolve(cloned.dir, written)


@pytest.mark.parametrize("written", ["origin/", "/main", "origin//main", "../origin/main"])
def test_resolve_refuses_a_malformed_name(written, cloned):
    with pytest.raises(repo_mod.TgitError):
        refs.resolve(cloned.dir, written)
