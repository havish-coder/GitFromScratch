"""M4: `branch -d <name>`. Real Git, working on a copy of the repository, is the oracle.

Git's refusals are `error:` with exit 1; tgit's are `fatal:` with 128 and change nothing.
"""

import shutil

import pytest

from test_refs import (  # noqa: F401
    assert_refused,
    ok,
    ours,
    pinned_env,
    repo,
    template,
    text,
    tgit,
)

# The fixture `repo`: main = second (checked out), other = first, second's parent is first.


def git_twin(git, repo, tmp_path):
    twin = tmp_path / "twin"
    shutil.copytree(repo.dir, twin / ".git")
    return lambda name: git("branch", "-d", name, cwd=twin, check=False), twin / ".git"


def branch_files(folder):
    """Every file and folder under refs/heads."""
    heads = folder / "refs" / "heads"
    return {
        p.relative_to(heads).as_posix(): p.read_bytes() if p.is_file() else None
        for p in heads.rglob("*")
    }


def assert_deletes_like_git(git, tgit, repo, tmp_path, name):
    delete, twin = git_twin(git, repo, tmp_path)
    theirs = delete(name)
    assert theirs.returncode == 0, theirs.stderr  # the oracle half
    head = repo.read("HEAD")
    code, out, err = tgit(repo.root, "branch", "-d", name)
    assert code == 0, err
    assert (out, err) == (theirs.stdout, b"")
    assert branch_files(repo.dir) == branch_files(twin)
    assert repo.read("HEAD") == head
    assert (repo.dir / "refs" / "heads").is_dir()
    assert not list(repo.dir.rglob("*.lock"))


def assert_delete_refused(git, tgit, repo, tmp_path, name):
    delete, _ = git_twin(git, repo, tmp_path)
    assert delete(name).returncode == 1  # Git refuses too
    before = branch_files(repo.dir)
    assert_refused(tgit, repo, "branch", "-d", name)
    assert branch_files(repo.dir) == before


# --- merged branches -------------------------------------------------------------


def behind_head(r):
    return "other"


def at_head(r):
    r.ref("same", r.second)
    return "same"


def second_parent_of_a_merge(r):
    side = r.commit("side", r.first)
    r.ref("side", side)
    r.ref("main", r.commit("merge", r.second, side))
    return "side"


def at_a_detached_head(r):
    third = r.commit("third", r.second)
    r.ref("x", third)
    r.head(third)
    return "x"


def merged_into_head_but_not_main(r):
    third = r.commit("third", r.second)
    r.ref("topic", third)
    r.ref("x", third)
    r.head("topic")
    return "x"


@pytest.mark.parametrize(
    "build",
    [behind_head, at_head, second_parent_of_a_merge, at_a_detached_head,
     merged_into_head_but_not_main],
)  # fmt: skip
def test_deleting_a_merged_branch_matches_git(build, repo, git, tgit, tmp_path):
    assert_deletes_like_git(git, tgit, repo, tmp_path, build(repo))


# --- refusals --------------------------------------------------------------------


def not_merged(r):
    r.ref("x", r.commit("third", r.second))
    return "x"


def merged_into_main_but_not_head(r):
    r.ref("x", r.second)
    r.head("other")
    return "x"


def current(r):
    return "main"


def missing(r):
    return "nope"


def a_folder_name(r):
    r.ref("feature/a", r.first)
    return "feature"


def nothing_counts_on_an_unborn_head(r):
    r.head("unborn")
    return "other"


@pytest.mark.parametrize(
    "build",
    [not_merged, merged_into_main_but_not_head, current, missing, a_folder_name,
     nothing_counts_on_an_unborn_head],
)  # fmt: skip
def test_refusing_to_delete(build, repo, git, tgit, tmp_path):
    assert_delete_refused(git, tgit, repo, tmp_path, build(repo))


@pytest.mark.parametrize("name", ["Other", "MAIN", "../../HEAD"])
def test_tgit_rule_a_name_that_is_not_exactly_a_branch_deletes_nothing(
    name, repo, git, tgit, tmp_path
):
    """Git on Windows deletes by any spelling: `MAIN` removes the checked-out `main`."""
    delete, _ = git_twin(git, repo, tmp_path)
    assert_refused(tgit, repo, "branch", "-d", name)
    assert set(branch_files(repo.dir)) == {"main", "other"}
    assert (delete(name).returncode == 0) == (name != "../../HEAD")


# --- folders ---------------------------------------------------------------------


def test_emptied_folders_go_and_the_name_can_be_a_branch(repo, git, tgit, tmp_path):
    repo.ref("a/b/c", repo.first)
    assert_deletes_like_git(git, tgit, repo, tmp_path, "a/b/c")
    assert not (repo.dir / "refs" / "heads" / "a").exists()
    ok(tgit(repo.root, "branch", "a"))
    assert repo.read("refs/heads/a") == repo.second.encode() + b"\n"


def test_a_folder_that_holds_another_branch_stays(repo, git, tgit, tmp_path):
    repo.ref("a/b/c", repo.first)
    repo.ref("a/x", repo.first)
    assert_deletes_like_git(git, tgit, repo, tmp_path, "a/b/c")
    assert not (repo.dir / "refs" / "heads" / "a" / "b").exists()
    assert repo.read("refs/heads/a/x") == repo.first.encode() + b"\n"


def test_deleting_the_last_branch_keeps_refs_heads(repo, git, tgit, tmp_path):
    (repo.dir / "refs" / "heads" / "other").unlink()
    repo.head(repo.second)  # detached
    assert_deletes_like_git(git, tgit, repo, tmp_path, "main")


# --- the marker and other writers ------------------------------------------------


@pytest.mark.parametrize(
    "marker", [b"other\n", b"merge other\n", b"reset --hard " + b"1" * 40 + b"\n"]
)
def test_an_unfinished_operation_blocks_deleting(marker, repo, tgit):
    (repo.dir / "SWITCHING").write_bytes(marker)
    assert_refused(tgit, repo, "branch", "-d", "other")
    assert (repo.dir / "SWITCHING").read_bytes() == marker


def test_another_writers_lock_is_fatal_and_survives(repo, tgit):
    lock = repo.dir / "refs" / "heads" / "other.lock"
    lock.write_bytes(b"someone else")
    assert_refused(tgit, repo, "branch", "-d", "other")
    assert lock.read_bytes() == b"someone else"
    assert repo.read("refs/heads/other") == repo.first.encode() + b"\n"
