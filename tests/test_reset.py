"""M4: `reset [--soft | --mixed | --hard] [<commit>]`, checked against real Git in a twin.

A merge in progress is made by real Git in the twin and copied into .tgit, so these tests
don't need `tgit merge`. "tgit rule" marks where tgit is stricter than Git on purpose.
"""

import hashlib
import os
import shutil
import stat
import struct

import pytest

from test_status import assert_fatal, ok, put, set_disk, snapshot
from test_switch import (  # noqa: F401
    assert_same_state,
    assert_untouched,
    blob_id,
    detach,
    disk_steps,
    git_run,
    locks,
    pair,
    pinned_env,
    restore,
    setup,
    tgit,
    with_,
    work_files,
)
from tgit.cli import main
from tgit.objects import write_object, write_tree

MERGE_FILES = ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE")


def merge_files(pair):
    return [name for name in MERGE_FILES if (pair.scratch / ".tgit" / name).exists()]


def assert_like_git(pair, *args, cwd="."):
    """`tgit reset ...` gives Git's output, files, index, HEAD and branches, and leaves no
    lock, marker or merge file."""
    theirs = git_run(pair, ("reset", *args), cwd)
    assert theirs.returncode == 0, theirs.stderr  # the oracle half
    code, out, err = pair.tgit(pair.scratch / cwd, "reset", *args)
    assert code == 0, err
    assert (out, err) == (theirs.stdout, theirs.stderr)
    assert_same_state(pair)
    assert not (pair.scratch / ".tgit" / "SWITCHING").exists()
    assert merge_files(pair) == []
    return out


def stored(pair, data):
    oid = blob_id(data)
    return (pair.scratch / ".tgit" / "objects" / oid[:2] / oid[2:]).is_file()


# --- the three modes against Git ------------------------------------------------

KEPT = {n: b"k\n" for n in ("unstaged", "staged", "both", "gone", "cached", "dropped")}
DEEP = {"d/e/f": b"deep\n", "d/g": b"g\n", "keep": b"k\n"}
ODD = {"empty": b"", "bin": bytes(range(256)), "dos": b"1\r\n2\r\n", "a b": b"s", "é": b"e"}
HEAD_A = with_(KEPT, a=b"1\n", old=b"o\n")

# name: (H, T, I or None for H, W or None for I)
STATES = {
    "clean": (HEAD_A, with_(KEPT, a=b"2\n", new=b"n\n"), None, None),
    "edited-staged-added-deleted-untracked": (
        HEAD_A,
        with_(KEPT, a=b"2\n", old=b"o2\n", new__n=b"n\n"),
        with_(HEAD_A, drop=("gone", "cached"), staged=b"S\n", both=b"S\n", added=b"A\n"),
        with_(
            HEAD_A,
            drop=("gone", "dropped"),  # deleted by hand
            unstaged=b"U\n",
            staged=b"S\n",
            both=b"W\n",
            added=b"A2\n",
            mine=b"untracked\n",
        ),
    ),
    "emptied-folders-go": (DEEP, {"keep": b"k\n"}, None, None),
    "a-folder-with-an-untracked-file-stays": (
        DEEP,
        {"keep": b"k\n"},
        None,
        with_(DEEP, d__e__mine=b"m"),
    ),
    "to-an-empty-tree": (DEEP, {}, None, None),
    "file-and-folder-trade-places": (
        {"f": b"file", "g/x/y": b"y"},
        {"f/x/y": b"y", "g": b"file"},
        None,
        None,
    ),
    "an-edited-file-becomes-a-folder": ({"f": b"1"}, {"f/x": b"x"}, None, {"f": b"mine"}),
    "odd-bytes-and-names": (ODD, with_(ODD, bin=b"\0", **{"é": b"e2"}), None, {"a b": b"edit"}),
    "staged-new-file-that-the-target-has": (
        {"k": b"k"},
        {"k": b"k", "n": b"theirs"},
        {"k": b"k", "n": b"mine"},
        None,
    ),
}


@pytest.mark.parametrize("mode", ["--mixed", "--hard"])
@pytest.mark.parametrize("state", STATES.values(), ids=STATES.keys())
def test_reset_to_another_commit_matches_git(state, mode, pair):
    setup(pair, *state)
    assert_like_git(pair, mode, "other")


@pytest.mark.parametrize("name", ["edited-staged-added-deleted-untracked", "to-an-empty-tree"])
def test_soft_reset_moves_only_the_branch(name, pair):
    setup(pair, *STATES[name])
    assert_like_git(pair, "--soft", "other")


DIRTY = STATES["edited-staged-added-deleted-untracked"]


@pytest.mark.parametrize(
    "args",
    [(), ("HEAD",), ("--mixed",), ("--hard",), ("--soft",), ("other",)],
    ids=lambda args: " ".join(args) or "bare",
)
def test_the_defaults_are_mixed_and_head(args, pair):
    setup(pair, *DIRTY)
    assert_like_git(pair, *args)


@pytest.mark.parametrize("mode", ["--soft", "--mixed", "--hard"])
def test_reset_of_a_detached_head_matches_git(mode, pair):
    main_oid, _ = setup(pair, *DIRTY)
    detach(pair, main_oid)
    assert_like_git(pair, mode, "other")


@pytest.mark.parametrize("mode", ["--mixed", "--hard"])
def test_reset_from_a_subfolder_matches_git(mode, pair):
    setup(pair, DEEP, with_(DEEP, d__g=b"new", top=b"t"), None, with_(DEEP, d__e__f=b"edit"))
    assert_like_git(pair, mode, "other", cwd="d")


def test_reset_by_short_hash_matches_git(pair):
    _, other = setup(pair, *DIRTY)
    assert_like_git(pair, "--hard", other[:8])


def test_hard_reset_replaces_and_removes_read_only_files(pair):
    setup(pair, {"a": b"1", "gone": b"g"}, {"a": b"2"})
    pair.both(lambda root: [os.chmod(root / n, stat.S_IREAD) for n in ("a", "gone")])
    assert_like_git(pair, "--hard", "other")


def test_hard_reset_stores_what_it_throws_away(pair):
    head = {"a": b"1\n", "b": b"2\n", "gone": b"3\n"}
    index = with_(head, b=b"staged b\n", added=b"staged new\n")
    thrown = {
        "a": b"unstaged edit of a\n",
        "b": b"edit after staging b\n",
        "added": b"edit after adding\n",
        "gone": b"edit of a file the target lacks\n",
    }
    setup(pair, head, {"a": b"1\n", "b": b"2\n"}, index, thrown)
    assert not any(stored(pair, data) for data in thrown.values())
    assert_like_git(pair, "--hard", "other")
    assert [n for n, data in thrown.items() if not stored(pair, data)] == []


# --- untracked files in the way of --hard ---------------------------------------

A = {"a": b"1\n", "keep": b"k\n"}

# name: (H, T, I, W). Git overwrites (or deletes) what is untracked here.
IN_THE_WAY = {
    "untracked-file": (A, with_(A, a=b"2", new=b"theirs"), None, with_(A, new=b"mine")),
    "untracked-folder-where-a-file-goes": (A, with_(A, n=b"file"), None, with_(A, n__x=b"mine")),
    "untracked-file-where-a-folder-goes": (A, with_(A, n__x=b"x"), None, with_(A, n=b"mine")),
    "untracked-inside-a-tracked-folder-that-becomes-a-file": (
        {"f/x": b"x"},
        {"f": b"file"},
        None,
        {"f/x": b"x", "f/mine": b"m"},
    ),
    "removed-from-the-index-then-edited": (
        A,
        with_(A, a=b"2"),
        {"keep": b"k\n"},
        with_(A, a=b"mine"),
    ),
}


@pytest.mark.parametrize("state", IN_THE_WAY.values(), ids=IN_THE_WAY.keys())
def test_tgit_rule_hard_reset_refuses_to_overwrite_an_untracked_file(state, pair):
    setup(pair, *state)
    assert_untouched(pair, "reset", "--hard", "other")
    assert git_run(pair, ("reset", "--hard", "other")).returncode == 0  # Git just does it


SAME = {
    "untracked-file": (A, with_(A, new=b"n"), None, with_(A, new=b"n", a=b"edit")),
    "removed-from-the-index": (A, with_(A, a=b"2"), {"keep": b"k\n"}, with_(A, a=b"2")),
}


@pytest.mark.parametrize("state", SAME.values(), ids=SAME.keys())
def test_hard_reset_accepts_an_untracked_file_that_holds_the_target(state, pair):
    setup(pair, *state)
    assert_like_git(pair, "--hard", "other")


# --- failures --------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [("nope",), ("--hard", "nope"), ("--soft", "0123456789"), ("--hard", "keep")],
    ids=" ".join,
)
def test_reset_to_an_unknown_name_is_fatal(args, pair):
    setup(pair, A, with_(A, a=b"2"), None, with_(A, a=b"mine"))
    assert git_run(pair, ("reset", *args[:-1], args[-1], "--")).returncode != 0
    assert_untouched(pair, "reset", *args)


@pytest.mark.parametrize(
    "args", [(), ("--soft",), ("--hard",), ("HEAD",)], ids=lambda a: " ".join(a) or "bare"
)
def test_tgit_rule_reset_of_an_unborn_branch_is_fatal(args, pair):
    pair.stage({"a": b"a\n"}, {"a": b"mine\n"})
    assert_untouched(pair, "reset", *args)
    succeeds = git_run(pair, ("reset", *args)).returncode == 0
    assert succeeds == (args != ("HEAD",))  # without a name, Git just does it


@pytest.mark.parametrize("lock", ["index.lock", "HEAD.lock", "refs/heads/main.lock"])
def test_another_writers_lock_is_fatal_and_survives(lock, pair):
    setup(pair, A, with_(A, a=b"2"))
    (pair.scratch / ".tgit" / lock).write_bytes(b"theirs")
    assert_untouched(pair, "reset", "--hard", "other")


def test_reset_is_refused_while_a_switch_is_unfinished(pair):
    setup(pair, A, with_(A, a=b"2"))
    (pair.scratch / ".tgit" / "SWITCHING").write_bytes(b"other\n")
    for args in (("--soft", "other"), ("--mixed",), ("--hard",)):
        assert b"tgit checkout other" in assert_untouched(pair, "reset", *args)


# --- a merge in progress ---------------------------------------------------------


def lines(**changes):
    rows = {f"l{n}": b"line %d" % n for n in range(1, 8)}
    rows.update(changes)
    return b"".join(row + b"\n" for row in rows.values())


BASE = {"c": lines(), "md": b"md\n", "dm": b"dm\n", "d/gone": b"g\n", "k": b"k\n"}
OURS = {"c": lines(l4=b"ours"), "dm": b"dm ours\n", "d/gone": b"g\n", "k": b"k\n", "both": b"o\n"}
THEIRS = {
    "c": lines(l4=b"theirs"),
    "md": b"md theirs\n",
    "new/n": b"new\n",
    "k": b"k\n",
    "both": b"t\n",
}


def files_only(root):
    return {k: v for k, v in work_files(root).items() if v is not None}


def index_of(listing):
    """A version 2 index holding what `ls-files -s` lists, with zero stat fields."""
    entries = []
    for line in listing.splitlines():
        meta, path = line.split(b"\t", 1)
        mode, oid, stage = meta.split()
        fields = struct.pack(">10I", 0, 0, 0, 0, 0, 0, int(mode, 8), 0, 0, 0)
        flags = struct.pack(">H", int(stage) << 12 | len(path))
        entry = fields + bytes.fromhex(oid.decode()) + flags + path
        entries.append(entry + b"\0" * (8 - len(entry) % 8))
    data = b"DIRC" + struct.pack(">II", 2, len(entries)) + b"".join(entries)
    return data + hashlib.sha1(data).digest()


def copy_objects(source, target):
    for path in (source / "objects").glob("??/*"):
        copy = target / "objects" / path.parent.name / path.name
        if not copy.exists():
            copy.parent.mkdir(exist_ok=True)
            copy.write_bytes(path.read_bytes())


MADE = {}  # each merge state is built once and then copied: processes are slow on Windows


def merging(pair, base=BASE, ours=OURS, theirs=THEIRS, conflicts=True):
    """main = ours and other = theirs, both on `old` = base, stopped in the middle of
    merging other: with conflicts, or clean but not committed. Returns the three hashes."""
    key = repr((base, ours, theirs, conflicts))
    if key not in MADE:
        oids = build_merge(pair, base, ours, theirs, conflicts)
        saved = pair.scratch.parent.parent / f"merge-state-{pair.scratch.parent.name}"
        for root in pair.roots:
            shutil.copytree(root, saved / root.name)
        MADE[key] = saved, oids
        return oids
    saved, oids = MADE[key]
    for root in pair.roots:
        shutil.rmtree(root)
        shutil.copytree(saved / root.name, root)
    return oids


def build_merge(pair, base, ours, theirs, conflicts):
    repo, twin = pair.scratch / ".tgit", pair.twin / ".git"

    def commit(files, message, *parents):
        stored_files = {n.encode(): write_object(repo, "blob", d) for n, d in files.items()}
        tree = write_tree(repo, stored_files)
        who = b"Ada <ada@example.com> 1700000000 +0000"
        body = b"tree %s\n" % tree.encode()
        body += b"".join(b"parent %s\n" % p.encode() for p in parents)
        body += b"author %s\ncommitter %s\n\n%s\n" % (who, who, message)
        return write_object(repo, "commit", body)

    old = commit(base, b"base")
    oids = {"old": old, "main": commit(ours, b"ours", old), "other": commit(theirs, b"theirs", old)}
    copy_objects(repo, twin)
    for name, oid in oids.items():
        for folder in (repo, twin):
            (folder / "refs" / "heads" / name).write_bytes(oid.encode() + b"\n")
    pair.stage(ours)

    how = () if conflicts else ("--no-ff", "--no-commit")
    result = pair.git(
        *("-c", "merge.conflictStyle=merge", "-c", "gc.auto=0"),
        *("merge", "-X", "no-renames", "-X", "diff-algorithm=myers", *how, "other"),
        cwd=pair.twin,
        check=False,
    )
    assert result.returncode == (1 if conflicts else 0), result
    copy_objects(twin, repo)
    set_disk(pair.scratch, files_only(pair.twin))
    for name in ("MERGE_HEAD", "MERGE_MSG"):
        (repo / name).write_bytes((twin / name).read_bytes())
    (repo / "MERGE_MODE").write_bytes(b"")
    (repo / "AUTO_MERGE").write_bytes(oids["main"].encode() + b"\n")
    listing = pair.git("ls-files", "-s", cwd=pair.twin)
    (repo / "index").write_bytes(index_of(listing))
    mine = pair.git("--git-dir=.tgit", "ls-files", "-s", cwd=pair.scratch)
    assert mine == listing  # the hand-written state is Git's state
    return oids


@pytest.mark.parametrize("target", ["HEAD", "old", "other"])
@pytest.mark.parametrize("mode", ["--mixed", "--hard"])
def test_reset_ends_a_merge_with_conflicts(mode, target, pair):
    merging(pair)
    both = lambda root: put(root, "mine", b"untracked\n")
    pair.both(both)
    assert_like_git(pair, mode, target)


@pytest.mark.parametrize("mode", ["--mixed", "--hard"])
def test_reset_ends_a_clean_uncommitted_merge(mode, pair):
    merging(pair, ours={**BASE, "c": lines(l1=b"ours")}, conflicts=False)
    assert_like_git(pair, mode)


def test_hard_reset_stores_a_half_made_fix(pair):
    merging(pair)
    half = b"half a fix\n"
    pair.both(lambda root: put(root, "c", half))
    assert not stored(pair, half)
    assert_like_git(pair, "--hard")
    assert stored(pair, half)


def test_soft_reset_is_refused_during_a_merge(pair):
    merging(pair)
    assert git_run(pair, ("reset", "--soft", "old")).returncode == 128
    assert_untouched(pair, "reset", "--soft", "old")
    assert_untouched(pair, "reset", "--soft")


def test_soft_reset_is_refused_during_a_resolved_merge(pair):
    merging(pair, ours={**BASE, "c": lines(l1=b"ours")}, conflicts=False)
    assert git_run(pair, ("reset", "--soft", "old")).returncode == 128
    assert_untouched(pair, "reset", "--soft", "old")


def test_leftovers_of_a_committed_merge_do_not_block_a_soft_reset(pair):
    """MERGE_HEAD is already a parent of HEAD: that merge is over."""
    repo = pair.scratch / ".tgit"
    oids = merging(pair, ours={**BASE, "c": lines(l1=b"ours")}, conflicts=False)
    done = pair.git("commit", "-q", "--no-edit", cwd=pair.twin, check=False)
    assert done.returncode == 0, done.stderr
    copy_objects(pair.twin / ".git", repo)
    (repo / "refs" / "heads" / "main").write_bytes(
        (pair.twin / ".git" / "refs" / "heads" / "main").read_bytes()
    )
    assert (repo / "MERGE_HEAD").read_bytes() == oids["other"].encode() + b"\n"
    assert_like_git(pair, "--soft", "old")


# --- stopped halfway -------------------------------------------------------------

STOP_H = {"a": b"a1\n", "d/old": b"o\n", "f": b"file\n", "g/x": b"gx\n", "k": b"k\n"}
STOP_T = {"a": b"a2\n", "new/n": b"n\n", "f/y": b"y\n", "g": b"gfile\n", "k": b"k\n"}
STOP_WORK = with_(STOP_H, a=b"my a\n", k=b"my k\n", mine=b"untracked\n")


def plain_hard(pair):
    _, other = setup(pair, STOP_H, STOP_T, with_(STOP_H, added=b"new\n"), STOP_WORK)
    return ("reset", "--hard", other)


def merge_hard(pair):
    oids = merging(pair)
    pair.both(lambda root: put(root, "c", b"half a fix\n"))
    return ("reset", "--hard", oids["old"])


def merge_mixed(pair):
    return ("reset", "--mixed", merging(pair)["old"])


def stored_objects(repo):
    return set((repo / "objects").glob("??/*"))


def rewind(root, saved, objects):
    """The folder and .tgit as before, without the objects written since."""
    restore(root, saved)
    for path in stored_objects(root / ".tgit") - objects:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        path.unlink()


def state_of(pair):
    """Everything a finished reset must reach."""
    repo = pair.scratch / ".tgit"
    refs = {p.name: p.read_bytes() for p in (repo / "refs" / "heads").iterdir()}
    return (
        work_files(pair.scratch),
        ok(pair.tgit(pair.scratch, "ls-files", "-s")),
        (repo / "HEAD").read_bytes(),
        refs,
        merge_files(pair),
        locks(repo),
        (repo / "SWITCHING").exists(),
    )


@pytest.mark.parametrize("how", ["error", "ctrl-c"])
@pytest.mark.parametrize(
    "scenario", [plain_hard, merge_hard, merge_mixed], ids=lambda f: f.__name__.replace("_", "-")
)
def test_a_stop_at_any_step_is_finished_by_the_named_command(
    scenario, how, pair, monkeypatch, capsysbinary
):
    args = scenario(pair)
    scratch, repo = pair.scratch, pair.scratch / ".tgit"
    before, objects = snapshot(scratch), stored_objects(repo)
    named = " ".join(args).encode()

    theirs = git_run(pair, args)
    assert theirs.returncode == 0, theirs.stderr
    with disk_steps(monkeypatch, scratch) as log:
        out = ok(pair.tgit(scratch, *args))
    total = len(log)
    assert out == theirs.stdout
    assert_same_state(pair)
    clean = state_of(pair)
    assert clean[4:] == ([], [], False)
    assert total >= 5, log

    for number in range(total):
        rewind(scratch, before, objects)
        error = OSError(5, "injected") if how == "error" else KeyboardInterrupt()
        code = None
        monkeypatch.chdir(scratch)
        capsysbinary.readouterr()
        with disk_steps(monkeypatch, scratch, number, error) as log:
            try:
                code = main(list(args))
            except KeyboardInterrupt:
                pass
        err = capsysbinary.readouterr().err
        assert len(log) > number, (number, log)
        op, path, _ = log[number]
        where = f"step {number}: {op} {path}; {err!r}"
        swallowed = how == "error" and code == 0
        if swallowed:  # only clearing up may be ignored
            assert op == "rmdir" or path.startswith(".tgit/tmp_"), where

        # no work is lost: every file is still somewhere on disk, or stored
        on_disk = set(files_only(scratch).values())
        for name, data in before.items():
            if data is not None and not name.startswith(".tgit/"):
                assert data in on_disk or stored(pair, data), (where, name)

        assert locks(repo) == [], where
        now = snapshot(scratch)
        now.pop(".tgit/SWITCHING", None)
        changed = now != before
        marked = (repo / "SWITCHING").exists()
        assert marked or not changed or swallowed, where  # tgit knows it isn't finished
        if changed and not swallowed:
            assert b"run the same command again to finish" in err, where
        if how == "error" and not swallowed:
            assert code == 128 and err.startswith(b"fatal: "), where

        if marked:
            assert (repo / "SWITCHING").read_bytes().rstrip(b"\n") == named, where
            for other in (("add", "."), ("commit", "-m", "x"), ("switch", "other")):
                told = assert_untouched(pair, *other)
                assert b"tgit " + named in told, (where, other, told)

        code, again, err = pair.tgit(scratch, *args)
        assert code == 0, (where, err)
        files, *rest = state_of(pair)
        if swallowed:  # an empty folder may be left
            assert {k: v for k, v in files.items() if v is not None} == {
                k: v for k, v in clean[0].items() if v is not None
            }, where
        else:
            assert files == clean[0], where
        assert rest == list(clean[1:]), where
        assert again == out, where


def test_a_reset_that_only_moves_the_branch_and_ends_a_merge_can_be_stopped(
    pair, monkeypatch, capsysbinary
):
    """Index and files hold the target already. Stopped between its two steps, HEAD has moved
    and MERGE_HEAD is still there, so a plain commit would get a wrong second parent."""
    oids = merging(pair)
    pair.stage(BASE)
    scratch, repo = pair.scratch, pair.scratch / ".tgit"
    before, args = snapshot(scratch), ("reset", "--mixed", oids["old"])
    with disk_steps(monkeypatch, scratch) as log:
        ok(pair.tgit(scratch, *args))
    at = [path for _, path, _ in log].index(".tgit/MERGE_HEAD")
    restore(scratch, before)
    monkeypatch.chdir(scratch)
    with disk_steps(monkeypatch, scratch, at, KeyboardInterrupt()):
        main(list(args))
    assert (repo / "MERGE_HEAD").exists()
    assert (repo / "refs" / "heads" / "main").read_bytes().strip().decode() == oids["old"]
    put(scratch, "k", b"next\n")
    for other in (("add", "k"), ("commit", "-m", "x")):
        assert b"tgit " + " ".join(args).encode() in assert_untouched(pair, *other)
    ok(pair.tgit(scratch, *args))
    assert merge_files(pair) == []


def test_a_stopped_reset_refuses_other_resets(pair):
    args = plain_hard(pair)
    repo = pair.scratch / ".tgit"
    with open(repo / "index", "rb"):  # held open: the index can't be replaced
        code, _, err = pair.tgit(pair.scratch, *args)
    assert code == 128 and err.startswith(b"fatal: "), err
    for other in (("--soft", "main"), ("--mixed", args[-1]), ("--hard", "main")):
        told = assert_untouched(pair, "reset", *other)
        assert b"tgit " + " ".join(args).encode() in told, (other, told)
    ok(pair.tgit(pair.scratch, *args))
    assert not (repo / "SWITCHING").exists()
