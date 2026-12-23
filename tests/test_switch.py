"""M2 piece 3: `switch`, `switch -c`, `checkout`, `checkout -b`, checked against real Git.

The rule that matters most: no work is ever lost. A refusal changes nothing at all (files,
index, HEAD, branches) and leaves no lock. A success matches a twin with a real .git.
Tests marked "tgit rule" are places where tgit refuses or behaves differently on purpose.
"""

import _winapi
import hashlib
import msvcrt
import os
import random
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path

import pytest

from conftest import PINNED
from test_status import Pair, assert_fatal, ok, put, set_disk, snapshot
from tgit.cli import main
from tgit.index import add
from tgit.objects import write_object
from tgit.repo import TgitError

HEADER = b"fatal: switching would lose work, so nothing was changed:"
FOOTER = b"Commit or move them first."
HALF_DONE_FOOTER = (
    b"An earlier run stopped halfway: move them out of the project, "
    b"then run the same command again."
)
UNFINISHED = b"fatal: a switch to other stopped halfway: finish it with `tgit checkout other`"


@pytest.fixture(autouse=True)
def pinned_env(monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key)
    for key, value in PINNED.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def tgit(monkeypatch, capsysbinary):
    def run(cwd, *args):
        monkeypatch.chdir(cwd)
        capsysbinary.readouterr()
        try:
            code = main(list(args))
        except SystemExit as exc:
            code = exc.code
        finally:
            monkeypatch.chdir(Path(cwd).anchor)  # never keep a test folder in use
        out, err = capsysbinary.readouterr()
        return code or 0, out, err

    return run


@pytest.fixture
def pair(git, tgit, scratch, tmp_path):
    return Pair(git, tgit, scratch, tmp_path / "twin")


def work_files(root):
    """The folder without the repository: names with exact case, bytes, and empty folders."""
    return {k: v for k, v in snapshot(root).items() if not k.startswith((".git/", ".tgit/"))}


def refs(repo):
    heads = repo / "refs" / "heads"
    return {p.relative_to(heads).as_posix(): p.read_bytes() for p in heads.rglob("*") if p.is_file()}


def locks(repo):
    return sorted(p.name for p in repo.rglob("*.lock"))


def setup(pair, head, target, index=None, work=None):
    """Branch `main` = head (checked out), branch `other` = target, then index and folder."""
    oids = pair.commits({"main": head, "other": target})
    index = head if index is None else index
    pair.stage(index, work)
    return oids["main"], oids["other"]


def detach(pair, oid):
    for root in pair.roots:
        repo = root / (".tgit" if root == pair.scratch else ".git")
        (repo / "HEAD").write_bytes(oid.encode() + b"\n")


def git_run(pair, args, cwd="."):
    command = ("-c", "advice.detachedHead=false", *args)
    return pair.git(*command, cwd=pair.twin / cwd, check=False)


def assert_same_state(pair):
    scratch, twin = pair.scratch, pair.twin
    assert work_files(scratch) == work_files(twin)
    stage = pair.git("ls-files", "--stage", cwd=twin)
    assert ok(pair.tgit(scratch, "ls-files", "--stage")) == stage
    assert (scratch / ".tgit" / "HEAD").read_bytes() == (twin / ".git" / "HEAD").read_bytes()
    assert refs(scratch / ".tgit") == refs(twin / ".git")
    assert locks(scratch / ".tgit") == []


def assert_like_git(pair, *args, cwd="."):
    theirs = git_run(pair, args, cwd)
    assert theirs.returncode == 0, theirs.stderr  # the oracle half
    code, out, err = pair.tgit(pair.scratch / cwd, *args)
    assert code == 0, err
    assert (out, err) == (theirs.stdout, theirs.stderr)
    assert_same_state(pair)


def assert_untouched(pair, *args, cwd="."):
    """`fatal:`, 128, and every file, the index, HEAD, the branches and locks as before."""
    before = snapshot(pair.scratch)
    result = pair.tgit(pair.scratch / cwd, *args)
    assert_fatal(result)
    assert snapshot(pair.scratch) == before
    return result[2]


def tabbed(err):
    return sorted(line for line in err.splitlines() if line.startswith(b"\t"))


# --- success: the same files, index, HEAD and messages as Git -----------------

A = {"a": b"1\n", "keep": b"k\n"}
B = {"a": b"2\n", "keep": b"k\n"}
DEEP = {"d/e/f": b"deep\n", "d/g": b"g\n", "keep": b"k\n"}
ODD = {"empty": b"", "bin": bytes(range(256)), "dos": b"1\r\n2\r\n", "a b": b"s", "é": b"e"}


def with_(base, drop=(), **changes):
    files = {k: v for k, v in base.items() if k not in drop}
    files.update({k.replace("__", "/"): v for k, v in changes.items()})
    return files


# name: (H, T, I or None for H, W or None for I)
KEPT = {n: b"k\n" for n in ("unstaged", "staged", "both", "gone", "cached")}
SWITCHES = {
    "modify-add-remove-and-odd-bytes": (with_(A, gone=b"g"), with_(ODD, a=b"2\n"), None, None),
    "to-an-empty-tree-emptied-folders-go": (DEEP, {}, None, None),
    "a-folder-with-an-untracked-file-stays": (
        DEEP,
        {"keep": b"k\n"},
        None,
        with_(DEEP, d__e__mine=b"m"),
    ),
    "file-and-folder-trade-places": (
        {"f": b"file", "g/x/y": b"y"},
        {"f/x/y": b"y", "g": b"file"},
        None,
        None,
    ),
    "name-changes-only-in-case": ({"README": b"1\n"}, {"readme": b"2\n"}, None, None),
    "every-change-to-an-unchanged-path-is-kept": (
        with_(KEPT, a=b"1"),
        with_(KEPT, a=b"2"),
        with_(KEPT, drop=("gone", "cached"), a=b"1", staged=b"S", both=b"S", new=b"n"),
        with_(KEPT, drop=("gone",), a=b"1", unstaged=b"U", staged=b"S", both=b"W", new=b"n"),
    ),
    "index-already-equals-the-target": (
        {"same": b"1", "edited": b"1", "lost": b"1", "dropped": b"1", "k": b"k"},
        {"same": b"2", "edited": b"2", "lost": b"2", "k": b"k"},
        {"same": b"2", "edited": b"2", "lost": b"2", "k": b"k"},
        {"same": b"2", "edited": b"3", "k": b"k"},
    ),
    "deleted-files-are-restored-or-dropped": (
        with_(A, gone=b"g"),
        B,
        None,
        {"keep": b"k\n"},
    ),
    "untracked-elsewhere-stays": (A, B, None, with_(A, notes__n=b"mine")),
}


@pytest.mark.parametrize("state", SWITCHES.values(), ids=SWITCHES.keys())
def test_switch_matches_git(state, pair):
    setup(pair, *state)
    assert_like_git(pair, "switch", "other")


def test_an_empty_folder_in_the_way_does_not_block(pair):
    setup(pair, A, with_(A, f=b"file"))
    pair.both(lambda root: (root / "f" / "hollow").mkdir(parents=True))
    assert_like_git(pair, "switch", "other")


def test_read_only_files_are_replaced_and_removed(pair):
    setup(pair, with_(A, gone=b"g"), B)

    def protect(root):
        for name in ("a", "gone"):
            os.chmod(root / name, stat.S_IREAD)

    pair.both(protect)
    assert_like_git(pair, "switch", "other")


def test_switch_from_a_subfolder(pair):
    setup(pair, DEEP, with_(DEEP, d__g=b"new", top=b"t"))
    assert_like_git(pair, "switch", "other", cwd="d")
    ours = ("--no-optional-locks", "--git-dir=.tgit", f"--work-tree={pair.scratch}")
    stage = pair.git(*ours, "ls-files", "--stage", cwd=pair.scratch)  # Git reads our index
    assert stage == pair.git("ls-files", "--stage", cwd=pair.twin)


def test_switch_to_the_current_branch_lists_kept_changes(pair):
    setup(pair, A, B, None, with_(A, a=b"mine"))
    assert_like_git(pair, "switch", "main")


@pytest.mark.parametrize(
    "command, index",
    [(("switch", "-c"), with_(A, keep=b"staged")), (("checkout", "-b"), None)],
    ids=["switch-dirty", "checkout-clean"],
)
def test_create_a_branch_and_switch_to_it(command, index, pair):
    setup(pair, A, B, index)
    assert_like_git(pair, *command, "topic/new")


def test_create_a_branch_in_an_unborn_repository(pair):
    pair.stage({"a": b"a\n"})
    assert_like_git(pair, "switch", "-c", "trunk")


def test_checkout_of_a_short_hash_detaches_head(pair):
    _, other = setup(pair, A, B, None, with_(A, keep=b"mine"))
    assert_like_git(pair, "checkout", other[:7])


@pytest.mark.parametrize(
    "args",
    [("switch", "other"), ("checkout", "{other}")],
    ids=["to-a-branch", "to-another-commit"],
)
def test_leaving_a_detached_head(args, pair):
    main_oid, other = setup(pair, A, B)
    detach(pair, main_oid)
    assert_like_git(pair, *[a.format(other=other) for a in args])


def test_checkout_head_stays_on_the_branch(pair):
    setup(pair, A, B, None, with_(A, a=b"mine"))
    assert_like_git(pair, "checkout", "HEAD")


def test_checkout_of_a_branch_named_like_a_file(pair):
    setup(pair, A, B)
    pair.commit(B, "keep")
    assert_like_git(pair, "checkout", "keep")


def test_a_branch_named_like_a_short_hash_wins(pair):
    main_oid, _ = setup(pair, A, B)
    name = main_oid[:4]
    pair.commit(B, name)
    theirs = git_run(pair, ("checkout", name))
    assert theirs.returncode == 0, theirs.stderr
    code, out, err = pair.tgit(pair.scratch, "checkout", name)
    assert (code, out) == (0, theirs.stdout), err
    assert err.endswith(b"Switched to branch '%s'\n" % name.encode())  # Git also warns first
    assert_same_state(pair)


# --- refusals: Git refuses too, and nothing at all changes --------------------

# name: (H, T, I, W)
REFUSALS = {
    "unstaged-edit": (A, B, None, with_(A, a=b"mine")),
    "staged-edit": (A, B, with_(A, a=b"mine"), None),
    "staged-edit-though-the-file-equals-the-target": (A, B, with_(A, a=b"mine"), B),
    "staged-delete-though-the-file-equals-the-target": (A, B, with_(A, drop=("a",)), B),
    "staged-delete-of-a-changing-file": (A, B, with_(A, drop=("a",)), None),
    "staged-new-file-the-target-also-has": (A, with_(A, new=b"theirs"), with_(A, new=b"mine"), None),
    "untracked-file-in-the-way": (A, with_(A, new=b"theirs"), None, with_(A, new=b"mine")),
    "untracked-file-differing-in-case": (A, with_(A, new=b"n"), None, with_(A, NEW=b"mine")),
    "cached-removal-of-a-changing-file": (A, B, with_(A, drop=("a",)), A),
    "several-at-once-after-a-good-change": (
        {"0": b"0", "p": b"1", "q": b"1"},
        {"0": b"9", "p": b"2", "q": b"2", "r": b"2"},
        None,
        {"0": b"0", "p": b"mine", "q": b"mine", "r": b"mine"},
    ),
}


@pytest.mark.parametrize("state", REFUSALS.values(), ids=REFUSALS.keys())
def test_switch_refuses_to_lose_work(state, pair):
    setup(pair, *state)
    before = snapshot(pair.twin)
    theirs = git_run(pair, ("switch", "other"))
    assert theirs.returncode != 0 and work_files(pair.twin) == {
        k: v for k, v in before.items() if not k.startswith(".git/")
    }
    err = assert_untouched(pair, "switch", "other")
    lines = err.splitlines()
    assert (lines[0], lines[-1]) == (HEADER, FOOTER)
    assert tabbed(err) == lines[1:-1] == tabbed(theirs.stderr)


# name: (H, T, W). Git refuses these; the file already holds what the switch would write.
ALREADY_THERE = {
    "unstaged-edit-equal-to-the-target": (A, B, B),
    "untracked-file-identical-to-the-target": (A, with_(A, new=b"n"), with_(A, new=b"n")),
    "one-file-done-one-not": (
        {"a": b"1", "b": b"1"},
        {"a": b"2", "b": b"2", "n/m": b"3"},
        {"a": b"2", "b": b"1", "n/m": b"3"},
    ),
}


def stage_lines(files):
    """What `ls-files --stage` prints for these files."""
    return b"".join(
        b"100644 %s 0\t%s\n" % (blob_id(data).encode(), path.encode())
        for path, data in sorted(files.items(), key=lambda item: item[0].encode())
    )


def blob_id(data):
    return hashlib.sha1(b"blob %d\0%s" % (len(data), data)).hexdigest()


@pytest.mark.parametrize("head, target, work", ALREADY_THERE.values(), ids=ALREADY_THERE.keys())
def test_tgit_rule_a_file_that_already_holds_the_target_is_accepted(head, target, work, pair):
    setup(pair, head, target, None, work)
    assert git_run(pair, ("switch", "other")).returncode != 0
    done = [pair.scratch / name for name, data in work.items() if target.get(name) == data]
    times = [path.stat().st_mtime_ns for path in done]
    ok(pair.tgit(pair.scratch, "switch", "other"))
    assert [path.stat().st_mtime_ns for path in done] == times  # not written again
    assert {k: v for k, v in work_files(pair.scratch).items() if v is not None} == target
    assert ok(pair.tgit(pair.scratch, "ls-files", "--stage")) == stage_lines(target)
    assert (pair.scratch / ".tgit" / "HEAD").read_bytes() == b"ref: refs/heads/other\n"
    assert locks(pair.scratch / ".tgit") == []


# The path Git names here is a folder; which one tgit names is not specified.
SWAPS = {
    "untracked-inside-a-folder-that-becomes-a-file": (
        {"f/x": b"x"},
        {"f": b"file"},
        None,
        {"f/x": b"x", "f/mine": b"m"},
    ),
    "untracked-file-where-a-folder-is-needed": (A, with_(A, n__x=b"x"), None, with_(A, n=b"mine")),
    "edited-file-that-becomes-a-folder": ({"f": b"1"}, {"f/x": b"x"}, None, {"f": b"mine"}),
}


@pytest.mark.parametrize("name", SWAPS)
def test_file_folder_swaps_never_lose_work(name, pair):
    command = "checkout" if name.startswith("edited") else "switch"
    setup(pair, *SWAPS[name])
    assert git_run(pair, (command, "other")).returncode != 0
    assert assert_untouched(pair, command, "other").startswith(HEADER)


# Git exits 0 here and silently drops the staged file (brief-3 section 6, point 2).
STAGED_IN_THE_WAY = {
    "staged-file-where-a-folder-is-needed": (A, with_(A, f__x=b"x"), with_(A, f=b"staged")),
    "staged-folder-where-a-file-is-needed": (A, with_(A, f=b"x"), with_(A, f__x=b"staged")),
    "staged-name-differing-only-in-case": (A, with_(A, README=b"t"), with_(A, readme=b"staged")),
    "staged-folder-differing-only-in-case": (A, with_(A, D__x=b"t"), with_(A, d__y=b"staged")),
}


@pytest.mark.parametrize("state", STAGED_IN_THE_WAY.values(), ids=STAGED_IN_THE_WAY.keys())
def test_tgit_rule_a_staged_file_is_never_dropped(state, pair):
    setup(pair, *state)
    assert assert_untouched(pair, "switch", "other").startswith(HEADER)


def test_tgit_rule_the_current_folder_is_not_turned_into_a_file(pair):
    setup(pair, {"f/x": b"x"}, {"f": b"file"})
    err = assert_untouched(pair, "switch", "other", cwd="f")
    assert b"current folder" in err and b"lose work" not in err, err


@pytest.mark.parametrize(
    "args",
    [
        ("switch", "nope"),
        ("switch", "{other}"),
        ("checkout", "keep"),  # a file, not a branch
        ("switch", "-c", "other"),
        ("switch", "-c", "Other"),
    ],
    ids=" ".join,
)
def test_bad_branch_arguments_change_nothing(args, pair):
    _, other = setup(pair, A, B, None, with_(A, keep=b"mine"))
    assert_untouched(pair, *[a.format(other=other) for a in args])


@pytest.mark.parametrize("lock", ["index.lock", "HEAD.lock"])
def test_tgit_rule_another_writers_lock_is_fatal_and_survives(lock, pair):
    setup(pair, A, B)
    (pair.scratch / ".tgit" / lock).write_bytes(b"theirs")
    assert_untouched(pair, "switch", "other")


def test_tgit_rule_packed_refs_is_fatal(pair):
    setup(pair, A, B)
    (pair.scratch / ".tgit" / "packed-refs").write_bytes(b"# pack-refs with: peeled\n")
    assert_untouched(pair, "switch", "other")


# name: (the path deleted in both, what stands there now)
STANDING = {"a-folder": ("f", "f/mine"), "a-file-over-its-folder": ("d/x", "d")}


@pytest.mark.parametrize("gone, mine", STANDING.values(), ids=STANDING.keys())
def test_tgit_rule_something_new_where_both_sides_deleted_does_not_block(gone, mine, pair):
    head = {gone: b"old", "k": b"k"}
    _, other = setup(pair, head, {"k": b"k"}, {"k": b"k"}, {"k": b"k", mine: b"mine"})
    assert git_run(pair, ("switch", "other")).returncode != 0  # Git is stricter than needed
    ok(pair.tgit(pair.scratch, "switch", "other"))
    assert work_files(pair.scratch)[mine] == b"mine"
    assert (pair.scratch / ".tgit" / "HEAD").read_bytes() == b"ref: refs/heads/other\n"
    assert locks(pair.scratch / ".tgit") == []


# --- hostile or broken trees: refused before anything is written --------------


def raw_tree(repo, *entries):
    data = b"".join(b"%s %s\0%s" % (mode, name, bytes.fromhex(oid)) for mode, name, oid in entries)
    return write_object(repo, "tree", data)


def raw_commit(repo, branch, tree):
    who = b"Ada <ada@example.com> 1700000000 +0000"
    body = b"tree %s\nauthor %s\ncommitter %s\n\nx\n" % (tree.encode(), who, who)
    oid = write_object(repo, "commit", body)
    (repo / "refs" / "heads" / branch).write_bytes(oid.encode() + b"\n")
    return oid


def bad_branch(tgit, scratch, inner):
    """Branch `bad`: a good new file `a0`, then a folder `zz` holding the bad entries."""
    ok(tgit(scratch, "init"))
    repo = scratch / ".tgit"
    put(scratch, "a", b"1\n")
    ok(tgit(scratch, "add", "a"))
    one = write_object(repo, "blob", b"1\n")
    raw_commit(repo, "main", raw_tree(repo, (b"100644", b"a", one)))
    good = write_object(repo, "blob", b"good\n")
    zz = raw_tree(repo, *[(mode, name, oid or good) for mode, name, oid in inner])
    return raw_commit(repo, "bad", raw_tree(repo, (b"100644", b"a0", good), (b"40000", b"zz", zz)))


def file_named(*names, mode=b"100644"):
    return [(mode, name, None) for name in names]


HOSTILE = {
    "dot-dot": file_named(b".."),
    "slash": file_named(b"a/b"),
    "dot-git": file_named(b".GIT"),
    "short-name-of-tgit": file_named(b"TGIT~1"),
    "reserved-name": file_named(b"con"),
    "duplicate": file_named(b"f", b"f"),
    "differ-only-in-case": file_named(b"README", b"readme"),
    "symlink-mode": file_named(b"l", mode=b"120000"),
    "missing-blob": [(b"100644", b"gone", "1" * 40)],
    "differ-only-in-sigma-case": file_named("x\u03a3".encode(), "x\u03c3".encode()),
}


@pytest.mark.parametrize("entries", HOSTILE.values(), ids=HOSTILE.keys())
def test_tgit_rule_a_bad_tree_writes_nothing(entries, tgit, scratch):
    commit = bad_branch(tgit, scratch, entries)
    for args in (("switch", "bad"), ("checkout", commit)):
        before = snapshot(scratch)
        assert_fatal(tgit(scratch, *args))
        assert snapshot(scratch) == before


@pytest.mark.parametrize("tracked", [False, True], ids=["new-folder", "tracked-folder"])
def test_tgit_rule_a_junction_is_never_written_or_deleted_through(tracked, pair, tmp_path):
    inside = with_(A, d__x=b"inside")
    other = with_(A, d__x=b"theirs", d__y=b"new")
    setup(pair, inside if tracked else A, A if tracked else other)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x").write_bytes(b"inside")  # even identical bytes are not ours to delete
    if tracked:
        shutil.rmtree(pair.scratch / "d")
    _winapi.CreateJunction(str(outside), str(pair.scratch / "d"))
    try:
        before = snapshot(pair.scratch / ".tgit")
        assert_fatal(pair.tgit(pair.scratch, "switch", "other"))
        assert snapshot(pair.scratch / ".tgit") == before
        assert snapshot(outside) == {"x": b"inside"}
        assert (pair.scratch / "d").is_junction()
        assert (pair.scratch / "a").read_bytes() == A["a"]
    finally:
        if (pair.scratch / "d").is_junction():
            os.rmdir(pair.scratch / "d")  # removes the junction, never what it points to


# --- broken half way -----------------------------------------------------------

HALF_H = {"a": b"a1", "b": b"b1", "old": b"o", "k": b"k"}
HALF_T = {"a": b"a2", "b": b"b2", "new": b"n", "k": b"k"}


def test_a_file_held_open_stops_the_switch_before_it_starts(pair):
    setup(pair, HALF_H, HALF_T)
    with open(pair.scratch / "b", "rb"):
        err = assert_untouched(pair, "switch", "other")
    assert err == b"fatal: b is in use by another program; nothing was changed\n"
    assert_like_git(pair, "switch", "other")


class Die(BaseException):
    """The process is gone: no handler or cleanup of tgit's can touch the disk after it."""


STEPS = ("rename", "replace", "unlink", "remove", "rmdir")


@contextmanager
def disk_steps(monkeypatch, root, fail_at=None, error=None):
    """Log each rename, delete and rmdir below `root` as [op, path, done]; make number
    `fail_at` raise `error`. After a Die every later one raises too."""
    log, dead = [], []
    real = {name: getattr(os, name) for name in STEPS}

    def wrap(name):
        def call(*args, **kwargs):
            if dead:
                raise Die()
            moving = name in ("rename", "replace")
            path = Path(os.path.abspath(args[1 if moving else 0]))
            deleting = name in ("unlink", "remove")
            if not path.is_relative_to(root) or (
                deleting and (path.name.endswith(".lock") or not os.path.lexists(path))
            ):
                return real[name](*args, **kwargs)
            log.append([name, path.relative_to(root).as_posix(), False])
            if len(log) - 1 == fail_at:
                if isinstance(error, Die):
                    dead.append(True)
                raise error
            result = real[name](*args, **kwargs)
            log[-1][2] = True
            return result

        return call

    with monkeypatch.context() as patch:
        for name in STEPS:
            patch.setattr(os, name, wrap(name))
        yield log


def restore(root, saved):
    """Put the folder and .tgit back as `snapshot` saw them; objects stay."""
    for folder in (root, root / ".tgit"):
        for child in folder.iterdir():
            if child.name not in (".tgit", "objects"):
                shutil.rmtree(child) if child.is_dir() else child.unlink()
    for name, data in saved.items():
        if data is None:
            (root / name).mkdir(parents=True, exist_ok=True)
        else:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data)


def without_folders(files):
    return {k: v for k, v in files.items() if v is not None}


STOP_H = {"a": b"a1", "d/old": b"o", "f": b"file", "g/x": b"gx", "k": b"k"}
STOP_T = {"a": b"a2", "new/n": b"n", "f/y": b"y", "g": b"gfile", "k": b"k"}
STOP_WORK = with_(STOP_H, k=b"my edit", mine=b"untracked")


def stop_project(pair):
    setup(pair, STOP_H, STOP_T, None, STOP_WORK)
    return snapshot(pair.scratch)


def finished_state(pair):
    scratch = pair.scratch
    return (
        work_files(scratch),
        ok(pair.tgit(scratch, "ls-files", "--stage")),
        (scratch / ".tgit" / "HEAD").read_bytes(),
    )


@pytest.mark.parametrize("how", ["error", "ctrl-c", "death"])
def test_a_stop_at_any_step_is_finished_by_the_same_command(how, pair, monkeypatch, capsysbinary):
    before = stop_project(pair)
    scratch, repo = pair.scratch, pair.scratch / ".tgit"
    with disk_steps(monkeypatch, scratch) as log:
        ok(pair.tgit(scratch, "switch", "other"))
    total = len(log)
    clean = finished_state(pair)
    assert total >= 8, log

    for number in range(total):
        restore(scratch, before)
        error = {"error": OSError(5, "injected"), "ctrl-c": KeyboardInterrupt(), "death": Die()}[how]
        code = None
        monkeypatch.chdir(scratch)
        capsysbinary.readouterr()
        with disk_steps(monkeypatch, scratch, number, error) as log:
            try:
                code = main(["switch", "other"])
            except (KeyboardInterrupt, Die):
                pass
        err = capsysbinary.readouterr().err
        assert len(log) > number, (number, log)  # the step was reached
        op, path, _ = log[number]
        where = f"step {number}: {op} {path}; {err!r}"
        done = {p for _, p, finished in log if finished}
        swallowed = how == "error" and code == 0
        if swallowed:  # only clearing up may be ignored
            assert op == "rmdir" or (op in ("unlink", "remove") and path.startswith(".tgit/")), where

        index_same = (repo / "index").read_bytes() == before[".tgit/index"]
        head_same = (repo / "HEAD").read_bytes() == before[".tgit/HEAD"]
        if not swallowed:
            assert index_same or ".tgit/index" in done, where
            assert head_same or ".tgit/HEAD" in done, where
        now = work_files(scratch)
        for name, data in without_folders(now).items():
            assert data in (STOP_WORK.get(name), STOP_T.get(name)), where
        assert (now["k"], now["mine"]) == (b"my edit", b"untracked"), where
        changed = now != {k: v for k, v in before.items() if not k.startswith(".tgit/")}
        changed = changed or not index_same or not head_same

        if how == "death":
            for lock in repo.rglob("*.lock"):
                lock.unlink()
        else:
            assert locks(repo) == [], where
        marked = (repo / "SWITCHING").exists()
        assert marked or not changed or swallowed, where  # tgit knows it isn't finished
        if how != "death" and not swallowed and changed:
            assert b"run the same command again to finish" in err, where
        if how == "error" and not swallowed:
            assert code == 128 and err.startswith(b"fatal: "), where
            if changed:
                assert err.startswith(b"fatal: stopped halfway at "), where
                if path in (".tgit/index", ".tgit/HEAD"):
                    assert err.startswith(b"fatal: stopped halfway at %s: " % path[6:].encode()), where
            if not (op in ("unlink", "remove") and path.startswith(".tgit/")):
                left = set(os.listdir(repo)) - {"HEAD", "index", "objects", "refs", "SWITCHING"}
                assert not left, where  # no temp file left behind

        if marked:  # following any other idea is refused, and changes nothing
            for args in (["add", "."], ["commit", "-m", "oops"], ["switch", "main"], ["switch", "-c", "x"]):
                err = assert_untouched(pair, *args)
                assert err.startswith(UNFINISHED), (where, args, err)

        code, out, err = pair.tgit(scratch, "switch", "other")
        assert code == 0, (where, err)
        files, stage, head = finished_state(pair)
        if swallowed:
            assert (without_folders(files), stage, head) == (without_folders(clean[0]), *clean[1:]), where
        else:
            assert (files, stage, head) == clean, where
        assert locks(repo) == [] and not (repo / "SWITCHING").exists(), where


def test_an_index_held_open_stops_at_the_index_and_a_rerun_finishes(pair):
    before = stop_project(pair)
    repo = pair.scratch / ".tgit"
    with open(repo / "index", "rb"):
        code, out, err = pair.tgit(pair.scratch, "switch", "other")
    assert code == 128 and err.startswith(b"fatal: stopped halfway at index: "), err
    assert b"run the same command again to finish" in err, err
    assert (repo / "index").read_bytes() == before[".tgit/index"]
    assert (repo / "HEAD").read_bytes() == before[".tgit/HEAD"]
    assert locks(repo) == []
    ok(pair.tgit(pair.scratch, "switch", "other"))
    assert without_folders(work_files(pair.scratch)) == with_(STOP_T, k=b"my edit", mine=b"untracked")
    assert ok(pair.tgit(pair.scratch, "ls-files", "--stage")) == stage_lines(STOP_T)


# --- something else touches the folder or the refs during a switch -------------


def interfere(patch, path, roles, before=None, after=None):
    """Around the first rename or delete that has `path` in one of `roles` ("from", "to",
    "delete"), run `before` and `after`."""
    fired = []

    def same(a):
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(str(path))

    def wrap(name, real):
        def call(*args, **kwargs):
            if name in ("rename", "replace"):
                src, dst = args[0], args[1]
                moving = os.path.abspath(src) != os.path.abspath(dst)
                hit = moving and (("from" in roles and same(src)) or ("to" in roles and same(dst)))
            else:
                hit = "delete" in roles and same(args[0])
            if not hit or fired:
                return real(*args, **kwargs)
            fired.append(name)
            if before:
                before()
            result = real(*args, **kwargs)
            if after:
                after()
            return result

        return call

    for name in ("rename", "replace", "unlink", "remove"):
        patch.setattr(os, name, wrap(name, getattr(os, name)))
    return fired


def assert_stopped_with_refs_unmoved(pair, result, saved):
    code, out, err = result
    assert code == 128 and err.startswith(b"fatal: stopped halfway at "), err
    for name in (".tgit/index", ".tgit/HEAD"):
        assert (pair.scratch / name).read_bytes() == saved[name]
    assert locks(pair.scratch / ".tgit") == []


@pytest.mark.parametrize("name", ["a", "old"], ids=["to-be-replaced", "to-be-removed"])
def test_a_save_at_the_last_moment_is_not_lost(name, pair, monkeypatch):
    setup(pair, HALF_H, HALF_T)
    saved, path = snapshot(pair.scratch), pair.scratch / name
    with monkeypatch.context() as patch:
        late = lambda: path.write_bytes(b"saved late\n")
        fired = interfere(patch, path, ("from", "to", "delete"), before=late)
        result = pair.tgit(pair.scratch, "switch", "other")
    assert fired
    assert path.read_bytes() == b"saved late\n"
    assert_stopped_with_refs_unmoved(pair, result, saved)


@pytest.mark.parametrize("name", ["a", "new"], ids=["replaced-file", "new-file"])
def test_a_file_appearing_in_the_gap_is_not_overwritten(name, pair, monkeypatch):
    setup(pair, HALF_H, HALF_T)
    saved, path = snapshot(pair.scratch), pair.scratch / name
    with monkeypatch.context() as patch:
        appear = lambda: path.write_bytes(b"appeared\n")
        fired = interfere(patch, path, ("to",), before=appear)
        result = pair.tgit(pair.scratch, "switch", "other")
    assert fired
    assert path.read_bytes() == b"appeared\n"
    assert_stopped_with_refs_unmoved(pair, result, saved)


def test_a_save_that_cannot_be_put_back_is_kept_and_named(pair, monkeypatch):
    setup(pair, HALF_H, HALF_T)
    saved, path = snapshot(pair.scratch), pair.scratch / "a"
    with monkeypatch.context() as patch:
        fired = interfere(
            patch,
            path,
            ("from",),
            before=lambda: path.write_bytes(b"saved late\n"),
            after=lambda: path.write_bytes(b"newer still\n"),
        )
        result = pair.tgit(pair.scratch, "switch", "other")
    assert fired
    assert path.read_bytes() == b"newer still\n"
    kept = [
        p
        for p in (pair.scratch / ".tgit").iterdir()
        if p.is_file() and p.read_bytes() == b"saved late\n"
    ]
    assert len(kept) == 1
    assert str(kept[0]).lower().encode() in result[2].lower(), result[2]
    assert_stopped_with_refs_unmoved(pair, result, saved)


def test_after_a_late_save_the_advice_leads_to_a_finished_switch(pair, monkeypatch):
    """Committing here would put the other branch's finished files on this one."""
    setup(pair, HALF_H, HALF_T)
    path = pair.scratch / "a"
    with monkeypatch.context() as patch:
        late = lambda: path.write_bytes(b"saved late\n")
        assert interfere(patch, path, ("from",), before=late) == []
        _, _, err = pair.tgit(pair.scratch, "switch", "other")
    assert b"move your version of a out of the project" in err, err

    lines = assert_untouched(pair, "switch", "other").splitlines()
    assert lines == [HEADER, b"\ta", HALF_DONE_FOOTER]

    path.unlink()  # moved away, as advised
    ok(pair.tgit(pair.scratch, "switch", "other"))
    assert without_folders(work_files(pair.scratch)) == HALF_T
    assert ok(pair.tgit(pair.scratch, "ls-files", "--stage")) == stage_lines(HALF_T)


def test_an_edit_after_a_stop_is_never_committed_with_the_other_branch(pair):
    """The only changed file is finished, then edited: nothing but the marker shows it."""
    setup(pair, {"a": b"1\n"}, {"a": b"2\n"})
    path = pair.scratch / "a"
    with open(pair.scratch / ".tgit" / "index", "rb"):
        assert pair.tgit(pair.scratch, "switch", "other")[0] == 128
    path.write_bytes(b"2\nmine\n")
    assert ok(pair.tgit(pair.scratch, "status")).splitlines()[:2] == [
        b"On branch main",
        b"A switch to other stopped halfway: finish it with `tgit checkout other`",
    ]
    assert assert_untouched(pair, "commit", "-m", "x").startswith(UNFINISHED)
    lines = assert_untouched(pair, "switch", "other").splitlines()
    assert lines == [HEADER, b"\ta", HALF_DONE_FOOTER]
    path.unlink()  # moved away, as advised
    ok(pair.tgit(pair.scratch, "checkout", "other"))
    assert path.read_bytes() == b"2\n"


def test_ordinary_refusals_suggest_a_commit_even_beside_a_deleted_file(pair):
    """Nothing was interrupted: a staged edit and a file deleted by hand."""
    index = with_(HALF_H, b=b"staged")
    setup(pair, HALF_H, HALF_T, index, with_(index, drop=("old",)))
    assert assert_untouched(pair, "switch", "other").splitlines() == [HEADER, b"\tb", FOOTER]


def test_an_unfinished_checkout_of_a_commit_can_be_finished_as_told(pair):
    _, other = setup(pair, HALF_H, HALF_T)
    with open(pair.scratch / ".tgit" / "index", "rb"):
        assert pair.tgit(pair.scratch, "checkout", other[:10])[0] == 128
    err = assert_untouched(pair, "switch", "other")  # the same files, but not the same HEAD
    assert b"finish it with `tgit checkout %s`" % other.encode() in err
    ok(pair.tgit(pair.scratch, "checkout", other))
    assert (pair.scratch / ".tgit" / "HEAD").read_bytes() == other.encode() + b"\n"


def test_branches_stay_put_while_a_switch_is_unfinished(pair):
    """If the target moved after a stop, the finished files would match neither commit."""
    main_oid, _ = setup(pair, HALF_H, HALF_T)
    with open(pair.scratch / ".tgit" / "index", "rb"):
        assert pair.tgit(pair.scratch, "switch", "other")[0] == 128
    for ref in ("refs/heads/other", "HEAD"):
        assert assert_untouched(pair, "update-ref", ref, main_oid).startswith(UNFINISHED)


@pytest.mark.parametrize("content", [b"", b"\xff\xfe\n", b"\0\0\0"])
def test_a_damaged_marker_still_explains_the_way_out(content, pair):
    setup(pair, HALF_H, HALF_T)
    (pair.scratch / ".tgit" / "SWITCHING").write_bytes(content)
    for args in (["add", "."], ["commit", "-m", "x"], ["switch", "other"]):
        err = assert_untouched(pair, *args)
        assert b"stopped halfway" in err and b"to give up instead, delete " in err, err
    assert b"stopped halfway" in ok(pair.tgit(pair.scratch, "status"))


@pytest.mark.parametrize("name", ["SWITCHING", "index", "HEAD"])
@pytest.mark.parametrize("after", [False, True], ids=["before-the-rename", "after-the-rename"])
def test_ctrl_c_around_a_rename_says_how_to_go_on(after, name, pair, monkeypatch):
    setup(pair, HALF_H, HALF_T)
    real, fired = os.replace, []

    def replace(src, dst):
        if Path(dst).name != name or fired:
            return real(src, dst)
        fired.append(name)
        if after:
            real(src, dst)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", replace)
        code, _, err = pair.tgit(pair.scratch, "switch", "other")
    assert fired and code == 128 and err.startswith(b"fatal: stopped "), err
    assert b"interrupted" in err and b"run the same command again" in err, err
    assert locks(pair.scratch / ".tgit") == []
    ok(pair.tgit(pair.scratch, "switch", "other"))
    assert without_folders(work_files(pair.scratch)) == HALF_T


def test_a_leftover_marker_lock_stops_the_switch_before_it_starts(pair):
    setup(pair, HALF_H, HALF_T)
    lock = pair.scratch / ".tgit" / "SWITCHING.lock"
    lock.write_bytes(b"")
    err = assert_untouched(pair, "switch", "other")
    assert b"SWITCHING.lock exists: delete it" in err and b"halfway" not in err, err
    lock.unlink()
    ok(pair.tgit(pair.scratch, "switch", "other"))


def test_no_other_command_gets_in_between_the_index_and_head(pair, monkeypatch):
    """The index is already free there, so only the marker keeps an `add` out."""
    setup(pair, HALF_H, HALF_T, None, with_(HALF_H, mine=b"staged meanwhile\n"))
    scratch, real, added = pair.scratch, os.replace, []

    def replace(src, dst):
        if Path(dst).name != "HEAD":
            return real(src, dst)
        if not added:
            with pytest.raises(TgitError, match="stopped halfway"):
                add(scratch / ".tgit", scratch, ["mine"])
            added.append(True)
        raise PermissionError(5, "held")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", replace)
        code, _, err = pair.tgit(scratch, "switch", "other")
    assert added and code == 128 and err.startswith(b"fatal: stopped halfway at HEAD: "), err

    ok(pair.tgit(scratch, "switch", "other"))
    ok(pair.tgit(scratch, "add", "mine"))
    done = with_(HALF_T, mine=b"staged meanwhile\n")
    assert ok(pair.tgit(scratch, "ls-files", "--stage")) == stage_lines(done)


@pytest.mark.parametrize("name, damage", [("a", "missing"), ("old", "truncated")])
def test_an_old_blob_the_store_does_not_hold_is_refused(name, damage, pair):
    setup(pair, HALF_H, HALF_T)
    oid = blob_id(HALF_H[name])
    stored = pair.scratch / ".tgit" / "objects" / oid[:2] / oid[2:]
    data = stored.read_bytes()
    os.chmod(stored, stat.S_IREAD | stat.S_IWRITE)
    stored.unlink() if damage == "missing" else stored.write_bytes(data[: len(data) // 2])
    assert_untouched(pair, "switch", "other")


def test_the_target_branch_cannot_move_during_the_switch(pair, monkeypatch):
    main_oid, other_oid = setup(pair, HALF_H, HALF_T)
    codes = []
    with monkeypatch.context() as patch:
        move = lambda: codes.append(main(["update-ref", "refs/heads/other", main_oid]))
        interfere(patch, pair.scratch / "a", ("from", "to"), before=move)
        code, out, err = pair.tgit(pair.scratch, "switch", "other")
    assert codes == [128], err
    assert code == 0, err
    assert refs(pair.scratch / ".tgit")["other"] == other_oid.encode() + b"\n"
    assert locks(pair.scratch / ".tgit") == []


def test_only_names_with_a_tilde_and_digit_are_written_first(pair, monkeypatch):
    setup(pair, {"k": b"k"}, {"k": b"k", "b": b"1", "y~y": b"2", "zz~1": b"3"})
    with disk_steps(monkeypatch, pair.scratch) as log:
        ok(pair.tgit(pair.scratch, "switch", "other"))
    written = [p for op, p, _ in log if op in ("rename", "replace") and p in ("b", "y~y", "zz~1")]
    assert written == ["zz~1", "b", "y~y"]


def test_a_kept_file_locked_during_the_switch_does_not_fail_it(pair, monkeypatch):
    setup(pair, HALF_H, HALF_T, None, with_(HALF_H, k=b"my edit"))
    held = []

    def lock_kept_file():
        handle = open(pair.scratch / "k", "r+b")
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 100)  # reading it now fails
        held.append(handle)

    try:
        with monkeypatch.context() as patch:
            interfere(patch, pair.scratch / "a", ("from", "to"), before=lock_kept_file)
            code, out, err = pair.tgit(pair.scratch, "switch", "other")
    finally:
        for handle in held:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 100)
            handle.close()
    assert held
    assert (code, out) == (0, b"M\tk\n"), err
    assert (pair.scratch / ".tgit" / "HEAD").read_bytes() == b"ref: refs/heads/other\n"


# --- many small random states --------------------------------------------------

PATHS = ("a", "b", "d/x", "d/y", "f", "f/g")


def valid(files):
    """A folder and a file can't share a name: drop whatever sits inside a file."""
    return {p: v for p, v in files.items() if not any(p.startswith(q + "/") for q in files)}


def mutate(rng, base, rate):
    files = dict(base)
    for path in PATHS:
        if rng.random() < rate:
            value = rng.choice((None, b"1\n", b"2\n", b"3\n"))
            files.pop(path, None)
            if value is not None:
                if "/" in path:
                    files.pop(path.split("/")[0], None)
                else:
                    files = {p: v for p, v in files.items() if not p.startswith(path + "/")}
                files[path] = value
    return valid(files)


def clashes(p, q):
    return p.startswith(q + "/") or q.startswith(p + "/")


def drops_staged_file(head, target, index):
    """Ruling 6.2: a staged file, kept as it is, sits where the target needs a file or folder."""
    return any(
        index[p] != head.get(p)
        and head.get(p) == target.get(p)
        and any(clashes(p, q) and target[q] != head.get(q) for q in target)
        for p in index
    )


def stands_where_deleted(head, target, index, work):
    """Ruling 6.9: a delete that is staged and that the target also made, with something else
    (an untracked folder, or an untracked file where its folder was) now in its place."""
    return any(
        p not in index and p not in target and any(clashes(p, q) for q in work.keys() - index.keys())
        for p in head
    )


def already_holds_target(head, target, index, work):
    """Fix 1: a changing path whose file is already the target's, with nothing staged."""
    return any(
        head.get(p) != target.get(p) and index.get(p) == head.get(p) and work.get(p) == target.get(p)
        for p in work
    )


def test_random_states_agree_with_git(git, tgit, tmp_path):
    rng = random.Random(20261242)
    base = tmp_path / "base"
    (base / "scratch").mkdir(parents=True)
    pair = Pair(git, tgit, base / "scratch", base / "twin")
    trees = [mutate(rng, {}, 0.8) for _ in range(5)]
    oids = pair.commits({f"c{i}": files for i, files in enumerate(trees)})
    commits = list(oids.values())

    seen = {"switched": 0, "refused": 0, "6.2": 0, "tgit only": 0}
    for number in range(20):
        here = tmp_path / str(number)
        shutil.copytree(base, here)
        pair.scratch, pair.twin = here / "scratch", here / "twin"
        pair.roots = (pair.scratch, pair.twin)
        h, t = rng.randrange(5), rng.randrange(5)
        head, target = trees[h], trees[t]
        index = mutate(rng, head, 0.12)
        work = mutate(rng, index, 0.12)
        state = f"#{number} H={head} I={index} W={work} T={target}"

        for repo in (pair.scratch / ".tgit", pair.twin / ".git"):
            (repo / "refs" / "heads" / "main").write_bytes(commits[h].encode() + b"\n")
            (repo / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        pair.stage(index, work)

        expected = pair.git_status()
        assert ok(tgit(pair.scratch, "status", "--porcelain")) == expected, state

        before = snapshot(pair.scratch)
        theirs = git_run(pair, ("switch", f"c{t}"))
        code, out, err = tgit(pair.scratch, "switch", f"c{t}")
        if code:
            assert code == 128 and err.startswith(HEADER), (state, err)
            assert snapshot(pair.scratch) == before, state
            if theirs.returncode == 0:
                assert drops_staged_file(head, target, index), state
                seen["6.2"] += 1
            else:
                seen["refused"] += 1
        elif theirs.returncode == 0:
            assert (out, err) == (theirs.stdout, theirs.stderr), state
            assert work_files(pair.scratch) == work_files(pair.twin), state
            stage = git("ls-files", "--stage", cwd=pair.twin)
            assert ok(tgit(pair.scratch, "ls-files", "--stage")) == stage, state
            head_now = (pair.scratch / ".tgit" / "HEAD").read_bytes()
            assert head_now == (pair.twin / ".git" / "HEAD").read_bytes(), state
            assert locks(pair.scratch / ".tgit") == [], state
            seen["switched"] += 1
        else:  # Git refused, tgit did not: the two cases the rulings allow
            assert stands_where_deleted(head, target, index, work) or already_holds_target(
                head, target, index, work
            ), (state, theirs.stderr)
            changing = {p for p in head.keys() | target.keys() if head.get(p) != target.get(p)}
            files, staged = dict(work), dict(index)
            for p in changing:
                for side in (files, staged):
                    side.pop(p, None)
                    if p in target:
                        side[p] = target[p]
            left = {k: v for k, v in work_files(pair.scratch).items() if v is not None}
            assert left == files, state
            assert ok(tgit(pair.scratch, "ls-files", "--stage")) == stage_lines(staged), state
            assert (pair.scratch / ".tgit" / "HEAD").read_bytes() == b"ref: refs/heads/c%d\n" % t, state
            assert locks(pair.scratch / ".tgit") == [], state
            seen["tgit only"] += 1
    assert seen["switched"] >= 8 and seen["refused"] >= 5, seen
    assert seen["6.2"], seen  # the other differences have deterministic cases above
