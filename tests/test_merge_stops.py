"""M4: `merge`, `merge --abort` and the `commit` that ends a merge, stopped at any step.

Every rename and delete below the project is made to fail in turn. After each stop no work is
lost and tgit knows it isn't finished; the same command then reaches the state of an
undisturbed run, which is first checked against real Git.
"""

import os
import stat

import pytest

from test_merge import (
    assert_like_git,
    both_put,
    diverge,
    git_side,
    history,
    merge_files_of,
    no_merge_files,
    read,
    text,
)
from test_status import assert_fatal, ok, snapshot
from test_switch import (  # noqa: F401
    disk_steps,
    locks,
    pair,
    pinned_env,
    refs,
    restore,
    tgit,
    work_files,
)
from tgit.cli import main
from tgit.objects import hash_object

HALF_FIX = b"half a fix\n"
UNRELATED = {"k": b"my edit\n", "mine": b"untracked\n"}
BASE = {"c": text("c"), "d/gone": b"g\n", "k": b"k\n"}
THEIRS = {"c": text("c", l5=b"theirs"), "new/n": b"n\n", "k": b"k\n"}


def fast_forward(pair):
    history(pair, [("main", [], BASE), ("other", ["main"], THEIRS)])


def clean_merge(pair):
    diverge(pair, BASE, {**BASE, "c": text("c", l1=b"ours")}, THEIRS)


def conflict(pair):
    diverge(pair, BASE, {**BASE, "c": text("c", l5=b"ours")}, THEIRS)


def waiting_merge(pair):
    conflict(pair)
    assert_like_git(pair, "merge", "other", code=1)
    both_put(pair, {"c": HALF_FIX})


# name: (how to set up, the command, its exit code, what a refusal must tell the user to run)
OPERATIONS = {
    "fast-forward": (fast_forward, ("merge", "other"), 0),
    "clean-merge": (clean_merge, ("merge", "other"), 0),
    "no-ff": (fast_forward, ("merge", "--no-ff", "other"), 0),
    "conflicted-merge": (conflict, ("merge", "other"), 1),
    "abort": (waiting_merge, ("merge", "--abort"), 0),
}


def stored(repo):
    return set((repo / "objects").glob("??/*"))


def rewind(root, saved, objects):
    """The folder and .tgit as before, without the objects written since."""
    restore(root, saved)
    for path in stored(root / ".tgit") - objects:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        path.unlink()


def state(pair):
    repo = pair.scratch / ".tgit"
    return (
        work_files(pair.scratch),
        ok(pair.tgit(pair.scratch, "ls-files", "--stage")),
        (repo / "HEAD").read_bytes(),
        refs(repo),
        merge_files_of(repo),
    )


def raw(root):
    """What a command can change, as bytes: files, index, HEAD, refs and the merge files."""
    repo = root / ".tgit"
    names = ("index", "HEAD", "MERGE_HEAD", "MERGE_MSG")
    return work_files(root), [read(repo / name) for name in names], refs(repo)


def run(monkeypatch, capsysbinary, root, args):
    monkeypatch.chdir(root)
    capsysbinary.readouterr()
    try:
        code = main(list(args))
    except KeyboardInterrupt:
        code = None
    except SystemExit as exc:  # a usage error
        code = exc.code
    return code, capsysbinary.readouterr().err


@pytest.mark.parametrize("how", ["error", "ctrl-c"])
@pytest.mark.parametrize("name", OPERATIONS)
def test_a_stop_at_any_step_is_finished_by_the_same_command(
    name, how, pair, monkeypatch, capsysbinary
):
    setup, args, wanted = OPERATIONS[name]  # `command`: --no-ff belongs to it
    command = f"`tgit {' '.join(args)}`".encode()
    setup(pair)
    both_put(pair, UNRELATED)
    scratch, repo = pair.scratch, pair.scratch / ".tgit"
    before, objects, start = snapshot(scratch), stored(repo), raw(scratch)

    assert git_side(pair, *args).returncode == wanted  # the oracle for the undisturbed run
    with disk_steps(monkeypatch, scratch) as log:
        code, err = run(monkeypatch, capsysbinary, scratch, args)
    assert code == wanted, err
    total, clean = len(log), state(pair)
    assert work_files(scratch) == work_files(pair.twin)
    assert clean[1] == pair.git("ls-files", "--stage", cwd=pair.twin)
    assert clean[3] == refs(pair.twin / ".git")
    assert clean[4] == merge_files_of(pair.twin / ".git")
    assert total >= 4, log

    for number in range(total):
        rewind(scratch, before, objects)
        error = OSError(5, "injected") if how == "error" else KeyboardInterrupt()
        with disk_steps(monkeypatch, scratch, number, error) as log:
            code, err = run(monkeypatch, capsysbinary, scratch, args)
        assert len(log) > number, (number, log)  # the step was reached
        op, path, _ = log[number]
        where = f"step {number}: {op} {path}; {err!r}"

        for file, data in work_files(scratch).items():
            if data is not None:
                assert data in (start[0].get(file), clean[0].get(file)), (where, file)
        for file, data in UNRELATED.items():
            assert (scratch / file).read_bytes() == data, where
        if name == "abort" and read(scratch / "c") != HALF_FIX:
            oid = hash_object("blob", HALF_FIX)  # dropped from the folder, so stored first
            assert (repo / "objects" / oid[:2] / oid[2:]).is_file(), where
        assert locks(repo) == [], where

        if how == "error" and code == wanted:  # only clearing up may be ignored
            assert op == "rmdir" or (op in ("unlink", "remove") and path.startswith(".tgit/")), where
            assert state(pair)[1:] == clean[1:], where
            assert not (repo / "SWITCHING").exists(), where
            continue

        changed = raw(scratch) != start
        marked = (repo / "SWITCHING").exists()
        assert marked or not changed, where  # tgit knows it isn't finished
        if how == "error":
            assert code == 128 and err.startswith(b"fatal: "), where
        if changed:
            assert b"run the same command again" in err or command in err, where

        if marked:
            for other in (["add", "."], ["add", "k"], ["commit", "-m", "x"], ["commit", "--no-edit"]):
                saved = snapshot(scratch)
                result = pair.tgit(scratch, *other)
                assert_fatal(result)
                assert snapshot(scratch) == saved, (where, other)
                assert command in result[2], (where, other, result[2])

        code, _, err = pair.tgit(scratch, *args)
        assert code == wanted, (where, err)
        assert state(pair) == clean, where
        assert locks(repo) == [] and not (repo / "SWITCHING").exists(), where


@pytest.mark.parametrize("how", ["error", "ctrl-c"])
def test_a_commit_stopped_before_removing_merge_head_is_not_a_merge_any_more(
    how, pair, monkeypatch, capsysbinary
):
    waiting_merge(pair)
    scratch, repo = pair.scratch, pair.scratch / ".tgit"
    pair.git("add", "c", cwd=pair.twin)
    ok(pair.tgit(scratch, "add", "c"))
    before, objects = snapshot(scratch), stored(repo)

    pair.git("commit", "--no-edit", cwd=pair.twin)
    with disk_steps(monkeypatch, scratch) as log:
        code, err = run(monkeypatch, capsysbinary, scratch, ["commit", "--no-edit"])
    assert code == 0, err
    assert refs(repo) == refs(pair.twin / ".git")
    steps = [path for _, path, _ in log]
    branch, gone = steps.index(".tgit/refs/heads/main"), steps.index(".tgit/MERGE_HEAD")
    assert branch < gone < steps.index(".tgit/MERGE_MSG"), steps

    rewind(scratch, before, objects)
    error = OSError(5, "injected") if how == "error" else KeyboardInterrupt()
    with disk_steps(monkeypatch, scratch, gone, error) as log:
        run(monkeypatch, capsysbinary, scratch, ["commit", "--no-edit"])
    assert log[gone][1:] == [".tgit/MERGE_HEAD", False], log
    assert refs(repo) == refs(pair.twin / ".git")  # the merge commit is there
    assert (repo / "MERGE_HEAD").exists() and locks(repo) == []

    both_put(pair, {"k": b"after the merge\n"})
    pair.git("add", "k", cwd=pair.twin)
    ok(pair.tgit(scratch, "add", "k"))
    pair.git("commit", "-m", "next", cwd=pair.twin)
    ok(pair.tgit(scratch, "commit", "-m", "next"))
    assert refs(repo) == refs(pair.twin / ".git")  # one parent, as Git's
    assert no_merge_files(repo)
    ok(pair.tgit(scratch, "switch", "other"))
