"""M5: clone, fetch, push and pull, each step compared with real Git and a bare remote.

`world.mine` (.tgit, over HTTP) and `world.theirs` (.git, over a folder) hold the same commits.
The two URLs are written in one form before anything is compared.
"""

import pytest

from small_forge import (  # noqa: F401
    BASE,
    LINES,
    STANDIN,
    complete,
    isolated,
    new_world,
    servers,
    shown,
    template,
    tree_of,
    world,
    write_files,
)

NEW = {"n": b"new\n", "sub/dir/blob": bytes(range(256)), "sub/empty": b""}


def changed(old, new):
    return LINES.replace(old + b"\n", new + b"\n")


def assert_refused(world, *args, needle=b""):
    """`fatal:` and 128, and nothing about the clone has changed."""
    repo = world.mine / ".tgit"
    before = (world.labels(repo), (repo / "HEAD").read_bytes(), tree_of(world.mine))
    config = (repo / "config").read_bytes()
    code, out, err = world.tg(*args)
    assert code == 128, (args, code, out, err)
    assert err.startswith(b"fatal: "), err
    assert needle in err, err
    assert out == b""
    assert (world.labels(repo), (repo / "HEAD").read_bytes(), tree_of(world.mine)) == before
    assert (repo / "config").read_bytes() == config
    return err


# --- fetch ------------------------------------------------------------------------------


def change_server(world):
    """main forward, x rewritten, gone deleted, nu new."""
    world.on_server("main", NEW)
    world.on_server("x", {"x": b"rewritten\n"}, frm="main")
    world.delete_on_server("gone")
    world.on_server("nu", {"nu": b"nu\n"}, frm="main")


def test_fetch_reports_new_forward_and_forced_branches_and_keeps_deleted_ones(world):
    change_server(world)
    world.write({"f": b"my edit\n", "untracked": b"mine\n"})  # fetch touches none of it
    world.like_git("fetch")
    complete(world.mine / ".tgit")


def test_fetch_prune_reports_and_drops_a_deleted_branch(world):
    change_server(world)
    world.like_git("fetch", "--prune")


def test_fetch_prune_after_a_fetch_only_drops(world):
    change_server(world)
    world.like_git("fetch")
    world.like_git("fetch", "--prune", "origin")


def test_fetch_with_nothing_changed_is_silent_and_asks_for_no_objects(world):
    out, err = world.like_git("fetch")
    assert (out, err) == (b"", b"")
    assert [r.kind for r in world.forge.log if r.kind == "fetch"] == []


def test_fetch_of_a_branch_that_points_at_objects_we_have_moves_the_label(world):
    world.server_git("update-ref", "refs/heads/again", world.tip("x"))
    world.like_git("fetch", "origin")


def test_fetch_sets_a_missing_origin_head_as_git_does(world):
    for side in (world.mine / ".tgit", world.theirs / ".git"):
        (side / "refs" / "remotes" / "origin" / "HEAD").unlink()
    world.on_server("main", NEW)
    world.like_git("fetch")


def test_fetch_uses_the_upstream_remote_then_the_only_remote(world):
    for side in (world.mine / ".tgit", world.theirs / ".git"):
        config = side / "config"
        config.write_bytes(config.read_bytes().replace(b'[branch "main"]', b'[branch "other"]'))
    world.on_server("main", NEW)
    world.like_git("fetch")


@pytest.mark.parametrize("old, new", [("x", "x/y"), ("x/y", "x")])
def test_fetch_with_a_name_clash_moves_the_others_and_names_prune(world, old, new):
    if old == "x/y":  # first make our origin/x/y
        world.delete_on_server("x")
        world.on_server("x/y", {"y": b"y\n"}, frm="main")
        world.like_git("fetch", "--prune")
    world.delete_on_server(old)
    world.on_server(new, {"clash": b"clash\n"}, frm="main")
    world.on_server("main", NEW)
    expected, (_, out, err) = world.run("fetch", code=1)
    assert STANDIN or b"tgit fetch --prune" in err, (err, expected.stderr)
    assert out == b""
    world.same()
    world.like_git("fetch", "--prune")


def test_fetch_prune_solves_a_name_clash_at_once(world):
    world.delete_on_server("x")
    world.on_server("x/y", {"y": b"y\n"}, frm="main")
    world.like_git("fetch", "--prune")


def test_fetch_of_an_unknown_remote_is_fatal(world):
    assert_refused(world, "fetch", "nosuch", needle=b"nosuch")
    assert world.forge.log == []


# --- push -------------------------------------------------------------------------------


def test_first_push_into_an_empty_repo_and_up_to_date(new_world):
    world = new_world().empty()
    world.commit({"f": LINES, "d/empty": b"", "bin": bytes(range(256))}, "first")
    world.like_git("push", "-u", "origin", "main")
    complete(world.srv)
    world.like_git("push", "-u", "origin", "main")  # Git reports the upstream again
    world.like_git("push")
    world.like_git("push", "origin", "main")


def test_push_without_names_goes_to_the_upstream(world):
    world.commit({"f": changed(b"two", b"TWO"), **NEW}, "mine")
    world.like_git("push")
    complete(world.srv)


def test_push_of_a_new_branch_with_u_sets_the_upstream(world):
    world.both("switch", "-c", "topic")
    world.commit(NEW, "topic work")
    world.like_git("push", "-u", "origin", "topic")


def test_push_of_a_new_branch_without_u_sets_no_upstream(world):
    world.both("switch", "-c", "topic")
    world.like_git("push", "origin", "topic")


def test_push_u_when_up_to_date_still_sets_the_upstream(world):
    world.both("switch", "x")
    repo, gitdir = world.mine / ".tgit", world.theirs / ".git"
    for side in (repo, gitdir):
        config = side / "config"
        config.write_bytes(config.read_bytes().split(b'[branch "x"]')[0])
    world.like_git("push", "-u", "origin", "x")


def test_push_is_rejected_fetch_first_then_non_fast_forward_and_force_wins(world):
    world.on_server("main", {"theirs": b"t\n"})
    world.commit({"mine": b"m\n"}, "mine")
    _, err = world.like_git("push", code=1)
    assert b"(fetch first)" in err
    assert [r.kind for r in world.forge.log if r.kind == "push"] == []  # nothing sent
    world.like_git("fetch")
    _, err = world.like_git("push", "origin", "main", code=1)
    assert b"(non-fast-forward)" in err
    assert [r.kind for r in world.forge.log if r.kind == "push"] == []
    world.like_git("push", "--force")


def test_push_force_without_a_fetch_first(world):
    world.on_server("main", {"theirs": b"t\n"})
    world.commit({"mine": b"m\n"}, "mine")
    world.like_git("push", "--force", "origin", "main")


def test_rejected_push_u_sets_no_upstream(world):
    world.both("switch", "-c", "topic")
    world.on_server("topic", {"theirs": b"t\n"}, frm="main")
    world.commit({"mine": b"m\n"}, "mine")
    world.like_git("push", "-u", "origin", "topic", code=1)


def test_push_of_a_branch_that_is_behind_is_rejected(world):
    world.on_server("main", {"theirs": b"t\n"})
    world.like_git("fetch")
    world.like_git("push", code=1)


def test_push_up_to_date_moves_a_stale_remote_label(world):
    old = world.gt_head()
    world.commit({"mine": b"m\n"}, "mine")
    world.like_git("push")
    for side in (world.mine / ".tgit", world.theirs / ".git"):
        label = side / "refs" / "remotes" / "origin" / "main"
        label.write_bytes(old.encode() + b"\n")
    world.like_git("push")


def test_push_with_a_stale_remote_label_asks_the_server(world):
    world.on_server("main", {"theirs": b"t\n"})
    world.like_git("pull")
    stale = world.gt("rev-parse", "HEAD~1", check=True)
    for side in (world.mine / ".tgit", world.theirs / ".git"):
        (side / "refs" / "remotes" / "origin" / "main").write_bytes(stale)
    world.commit({"mine": b"m\n"}, "mine")
    world.like_git("push")


@pytest.mark.parametrize("prior", ["x is known", "x is gone from here"])
def test_push_delete_of_a_branch(world, prior):
    if prior == "x is gone from here":
        for side in (world.mine / ".tgit", world.theirs / ".git"):
            run = "update-ref", "-d", "refs/remotes/origin/x"
            world.gt(f"--git-dir={side}", *run, check=True)
    world.like_git("push", "--delete", "origin", "x")


def test_push_delete_of_the_current_local_branch_keeps_it_here(world):
    world.both("switch", "x")
    world.like_git("push", "--delete", "origin", "x")


def test_push_delete_of_the_servers_head_branch_is_rejected_by_it(world):
    world.like_git("push", "--delete", "origin", "main", code=1)


@pytest.mark.parametrize("how", ["never there", "deleted by someone else"])
def test_push_delete_of_a_branch_the_server_lacks_is_refused(world, how):
    name = "nosuch" if how == "never there" else "gone"
    if how != "never there":
        world.delete_on_server("gone")
    theirs = world.gt("push", "--delete", "origin", name)
    assert theirs.returncode == 1 and b"remote ref does not exist" in theirs.stderr
    assert_refused(world, "push", "--delete", "origin", name, needle=name.encode())


@pytest.mark.parametrize("args", [("--delete",), ("--delete", "origin"), ("origin",)])
def test_push_needs_both_names_or_none(world, args):
    assert_refused(world, "push", *args)
    assert [r.kind for r in world.forge.log if r.kind == "push"] == []


def assert_same_first_line(world, *args):
    theirs = world.gt(*args)
    assert theirs.returncode == 128, theirs.stderr
    err = assert_refused(world, *args)
    assert err.split(b"\n")[0] == theirs.stderr.split(b"\n")[0].replace(b"git ", b"tgit ")


def test_push_without_an_upstream_says_it_as_git_does(world):
    world.both("switch", "-c", "topic")
    assert_same_first_line(world, "push")


def test_push_on_a_detached_head_says_it_as_git_does(world):
    world.both("checkout", world.gt_head())
    assert_same_first_line(world, "push")


def test_push_to_an_upstream_of_another_name_says_it_as_git_does(world):
    world.both("switch", "-c", "topic")
    for side in (world.mine / ".tgit", world.theirs / ".git"):
        config = side / "config"
        config.write_bytes(
            config.read_bytes()
            + b'[branch "topic"]\n\tremote = origin\n\tmerge = refs/heads/main\n'
        )
    assert_same_first_line(world, "push")


@pytest.mark.parametrize("args", [("origin", "nosuch"), ("-u", "origin", "nosuch")])
def test_push_of_a_local_branch_that_is_not_there_is_refused(world, args):
    theirs = world.gt("push", *args)
    assert theirs.returncode == 1 and b"does not match any" in theirs.stderr
    assert_refused(world, "push", *args, needle=b"nosuch")


def test_push_from_a_clone_of_an_empty_repo_without_commits_is_refused(new_world):
    world = new_world().empty()
    assert world.gt("push").returncode != 0
    assert_refused(world, "push")


# --- clone ------------------------------------------------------------------------------


def clone(world, folder=None, suffix="", code=0):
    """`git clone` and `tgit clone`, each in its own parent; compare what they made."""
    parents = world.root / "c-mine", world.root / "c-theirs"
    for parent in parents:
        parent.mkdir(exist_ok=True)
    extra = () if folder is None else (folder,)
    args = ("clone", world.url + suffix, *extra)
    theirs = ("clone", "--template=", world.bare.as_posix() + suffix.removeprefix(".git"), *extra)
    expected, (_, out, err) = world.run(
        *args, theirs=theirs, code=code, cwd=parents[0], gt_cwd=parents[1]
    )
    assert out == expected.stdout == b""
    assert err == world.normal(expected.stderr)
    world.mine, world.theirs = (parent / (folder or "shop") for parent in parents)
    assert [p.name for p in parents[0].iterdir()] == [p.name for p in parents[1].iterdir()]
    world.same()
    return err


def test_clone_makes_what_git_clone_makes(world):
    world.on_server("main", NEW)
    clone(world)
    complete(world.mine / ".tgit")
    world.like_git("fetch")
    world.like_git("pull")
    world.commit({"after": b"clone\n"}, "after clone")
    world.like_git("push")


@pytest.mark.parametrize("suffix", [".git", "/", ".git/"])
def test_clone_names_the_folder_as_git_does(world, suffix):
    clone(world, suffix=suffix)


@pytest.mark.parametrize("folder", ["copy", "q/w/z"])
def test_clone_into_a_named_folder(world, folder):
    parents = world.root / "c-mine", world.root / "c-theirs"
    for parent in parents:
        parent.mkdir()
    expected, (_, _, err) = world.run(
        "clone", world.url, folder,
        theirs=("clone", "--template=", world.bare.as_posix(), folder),
        cwd=parents[0], gt_cwd=parents[1],
    )
    assert err == world.normal(expected.stderr)
    world.mine, world.theirs = parents[0] / folder, parents[1] / folder
    world.same()


def test_clone_into_an_existing_empty_folder(world):
    for parent in ("c-mine", "c-theirs"):
        (world.root / parent / "there").mkdir(parents=True)
    clone(world, folder="there")


@pytest.mark.parametrize("what", ["a folder with a file", "a file", "a repo"])
def test_clone_refuses_a_target_that_is_not_empty(world, what):
    target = world.root / "target"
    if what == "a file":
        target.write_bytes(b"keep")
    else:
        inside = "keep" if what == "a folder with a file" else ".tgit/HEAD"
        write_files(target, {inside: b"keep"})
    before = tree_of(world.root / "target", skip=()) if target.is_dir() else target.read_bytes()
    code, out, err = world.tg("clone", world.url, "target", cwd=world.root)
    assert code == 128 and err.startswith(b"fatal: ") and out == b"", (code, err)
    after = tree_of(world.root / "target", skip=()) if target.is_dir() else target.read_bytes()
    assert after == before


def test_clone_of_an_empty_repo_warns_and_can_push_and_pull(new_world):
    world = new_world().empty()
    err = clone(world)
    assert b"You appear to have cloned an empty repository" in err
    world.commit({"f": LINES}, "first")
    world.like_git("push")


def test_clone_of_a_repo_with_only_another_branch_checks_out_nothing(new_world):
    world = new_world().empty()
    world.on_server("dev", BASE, frm=None)
    err = clone(world)
    assert b"remote HEAD refers to nonexistent ref" in err
    world.like_git("switch", "dev", stderr=True)


def test_clone_of_a_repo_that_is_not_there_leaves_nothing(world):
    url = world.url.removesuffix("shop") + "nosuch"
    (world.root / "kept").mkdir()
    for target in ((), ("kept",)):
        code, out, err = world.tg("clone", url, *target, cwd=world.root)
        assert code == 128 and out == b"", (code, err)
        assert f"repository '{url}' not found".encode() in err, err
    assert not (world.root / "nosuch").exists()
    assert list((world.root / "kept").iterdir()) == []


# --- pull -------------------------------------------------------------------------------


def test_pull_when_up_to_date(world):
    world.like_git("pull")


def test_pull_when_only_we_are_ahead(world):
    world.commit({"mine": b"m\n"}, "mine")
    world.like_git("pull")


def test_pull_fast_forwards(world):
    world.on_server("main", {**NEW, "g": None, "f": changed(b"two", b"TWO")})
    world.like_git("pull")
    complete(world.mine / ".tgit")


def test_pull_of_a_clean_merge_makes_gits_commit(world):
    world.on_server("main", {"f": changed(b"two", b"TWO"), **NEW})
    world.commit({"f": changed(b"eight", b"EIGHT")}, "mine")
    _, (_, out, err) = world.run("pull")
    assert b"Merge made.\n" in out and b"Auto-merging f\n" in out, (out, err)
    world.adopt()  # tgit's commit is the one Git would make with this message
    theirs = world.gt("log", "-1", "--format=%s", check=True)
    assert theirs == f"Merge branch 'main' of {world.url}\n".encode()
    world.same()
    world.like_git("push")


def test_pull_of_a_clean_merge_prints_what_git_prints(world):
    world.on_server("main", {"f": changed(b"two", b"TWO")})
    world.commit({"f": changed(b"eight", b"EIGHT")}, "mine")
    expected, (_, out, err) = world.run("pull")
    assert out == shown(expected.stdout)
    assert err == world.normal(expected.stderr)


def test_pull_into_another_branch_than_main_says_into_it(world):
    world.both("switch", "x")
    world.on_server("x", {"f": changed(b"two", b"TWO")})
    world.commit({"f": changed(b"eight", b"EIGHT")}, "mine")
    world.run("pull")
    world.adopt()
    subject = world.gt("log", "-1", "--format=%s", check=True)
    assert subject == f"Merge branch 'x' of {world.url} into x\n".encode()
    world.same()


def finish_conflict(world, files):
    """Resolve, commit both, and give both merge commits the same words."""
    world.stage(files)
    world.gt("commit", "-q", "--no-edit", check=True)
    code, _, err = world.tg("commit", "--no-edit")
    assert code == 0, err
    world.adopt()


def test_pull_conflict_leaves_what_git_leaves_and_can_be_finished(world):
    world.on_server("main", {"f": changed(b"two", b"THEIRS"), "n": b"n\n"})
    world.commit({"f": changed(b"two", b"MINE")}, "mine")
    expected, (_, out, err) = world.run("pull", code=1)
    assert out == expected.stdout
    assert err == world.normal(expected.stderr)
    marked = (world.mine / "f").read_bytes()
    assert b">>>>>>> " + world.tip().encode() + b"\n" in marked
    for name in ("MERGE_HEAD", "MERGE_MSG"):
        mine = (world.mine / ".tgit" / name).read_bytes()
        assert world.normal(mine) == world.normal((world.theirs / ".git" / name).read_bytes())
    stage = world.gt("ls-files", "--stage", check=True)
    assert world.tg("ls-files", "--stage")[1] == stage
    finish_conflict(world, {"f": changed(b"two", b"BOTH")})
    world.same()
    world.like_git("push")


@pytest.mark.parametrize("staged", [False, True])
def test_pull_on_an_unborn_branch_takes_the_commit(new_world, staged):
    world = new_world().empty()
    world.on_server("main", BASE, frm=None)
    if staged:
        world.stage({"mine": b"kept\n"})
    world.write({"untracked": b"mine\n"})
    expected, (_, out, _) = world.run("pull")
    assert out == expected.stdout == b""
    world.same()


@pytest.mark.parametrize("how", ["untracked", "staged"])
def test_pull_on_an_unborn_branch_refuses_a_file_in_the_way(new_world, how):
    world = new_world().empty()
    world.on_server("main", BASE, frm=None)
    (world.stage if how == "staged" else world.write)({"f": b"in the way\n"})
    assert world.gt("pull", "--no-rebase").returncode != 0
    code, _, err = world.tg("pull")
    assert code == 128 and b"fatal: " in err and b"f" in err, (code, err)
    world.same()


def test_pull_on_an_unborn_branch_of_an_empty_server_is_fatal(new_world):
    world = new_world().empty()
    assert world.gt("pull", "--no-rebase").returncode == 1
    code, _, err = world.tg("pull")
    assert code == 128 and b"refs/heads/main" in err, (code, err)
    world.same()


@pytest.mark.parametrize(
    "local, edit",
    [
        ("nothing", {"f": b"dirty\n"}),
        ("a commit", {"f": b"dirty\n"}),
        ("nothing", {"n": b"untracked\n"}),
        ("a commit", {"n": b"untracked\n"}),
    ],
    ids=["ff dirty", "merge dirty", "ff untracked", "merge untracked"],
)
def test_pull_refuses_to_lose_work_but_has_fetched(world, local, edit):
    world.on_server("main", {"f": changed(b"two", b"TWO"), "n": b"n\n"})
    if local == "a commit":
        world.commit({"mine": b"m\n"}, "mine")
    world.write(edit)
    assert world.gt("pull", "--no-rebase").returncode != 0
    code, _, err = world.tg("pull")
    assert code == 128 and b"fatal: " in err and next(iter(edit)).encode() in err, (code, err)
    world.same()


def test_pull_when_the_server_no_longer_has_the_upstream(world):
    world.both("switch", "x")
    world.delete_on_server("x")
    world.on_server("main", NEW)
    theirs = world.gt("pull", "--no-rebase")
    assert theirs.returncode == 1 and b"refs/heads/x" in theirs.stderr
    code, out, err = world.tg("pull")
    assert code == 128 and out == b"", (code, err)
    assert b"fatal: " in err and b"'refs/heads/x'" in err, err
    world.same()


def detach(world):
    world.both("checkout", world.gt_head())


def without_upstream(world):
    world.both("switch", "-c", "topic")


def merging(world):
    head = world.mine / ".tgit" / "MERGE_HEAD"
    head.write_bytes((world.mine / ".tgit" / "refs" / "remotes" / "origin" / "x").read_bytes())
    (world.mine / ".tgit" / "MERGE_MSG").write_bytes(b"Merge x\n")


def unfinished(world):
    (world.mine / ".tgit" / "SWITCHING").write_bytes(b"x\n")


@pytest.mark.parametrize(
    "state, needle",
    [(detach, b""), (without_upstream, b""), (merging, b"merge"), (unfinished, b"tgit checkout x")],
)
def test_pull_refuses_before_any_request(world, state, needle):
    state(world)
    world.on_server("main", NEW)
    world.forge.log.clear()
    assert_refused(world, "pull", needle=needle)
    assert world.forge.log == []


# --- two people, as in the acceptance scenario ----------------------------------------


def test_two_clones_work_in_turn(world, template):
    a, b = world, world.another(template, "b")
    a.commit({"f": changed(b"five", b"A")}, "story a")
    a.like_git("push")
    b.commit({"f": changed(b"five", b"B")}, "story b")
    b.like_git("push", code=1)
    b.run("pull", code=1)
    finish_conflict(b, {"f": changed(b"five", b"A and B")})
    b.same()
    b.like_git("push")
    a.like_git("pull")
    assert tree_of(a.mine) == tree_of(b.mine)
    assert a.head() == b.head() == a.tip()
    complete(a.mine / ".tgit")
    complete(a.srv)


def test_two_clones_edit_different_lines_of_one_file_without_a_conflict(world, template):
    a, c = world, world.another(template, "c")
    a.commit({"f": changed(b"two", b"A")}, "story a")
    a.like_git("push")
    c.commit({"f": changed(b"eight", b"C")}, "story c")
    c.like_git("push", code=1)
    c.run("pull")
    c.adopt()
    c.same()
    c.like_git("push")
    a.like_git("pull")
    assert (a.mine / "f").read_bytes() == changed(b"two", b"A").replace(b"eight", b"C")


def test_a_clone_leaves_the_repository_of_another_clone_alone(tmp_path, monkeypatch):
    """Two clones into one folder at once: the loser must not delete the winner's work."""
    from tgit import forge_api, remote
    from tgit.repo import TgitError

    monkeypatch.setenv("TINYFORGE_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    forge_api.store_token("http://127.0.0.1:1", "ada", "t")  # port 1: nobody answers
    theirs = tmp_path / "shop" / ".tgit" / "HEAD"

    def say(line):  # called after the folder was looked at and before it is made
        theirs.parent.mkdir(parents=True)
        theirs.write_bytes(b"ref: refs/heads/main\n")

    with pytest.raises(TgitError, match="already exists"):
        remote.clone("http://127.0.0.1:1/ada/shop", None, tmp_path, say)
    assert theirs.read_bytes() == b"ref: refs/heads/main\n"
