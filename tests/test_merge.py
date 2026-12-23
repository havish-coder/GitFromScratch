"""M4 pieces 5 and 6: `merge`, the `commit` that finishes a merge, and `merge --abort`.

The oracle is a twin repository where real Git does the same (Myers diff, no renames, two-way
markers), with pinned dates. Git runs first, so a failure after it is about tgit.
Tests with "tgit_rule" in their name are places where tgit differs from Git on purpose.
"""

import os
import random
import shutil

import pytest

from conftest import PINNED
from test_status import Pair, assert_fatal, ok, put, set_disk, snapshot
from test_switch import locks, pair, pinned_env, refs, tgit, work_files  # noqa: F401
from tgit.objects import hash_object

ORACLE = ("-c", "merge.conflictStyle=merge", "merge", "--no-edit")
OPTIONS = ("-X", "no-renames", "-X", "diff-algorithm=myers")
MERGE_FILES = ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE")


# --- helpers (test_merge_stops.py uses them too) -------------------------------------------


def history(pair, commits, head="main"):
    """[(branch, parent branches, files)]: one commit per branch, built by one fast-import
    and copied into .tgit. `head` is then checked out on both sides. Returns {branch: hash}."""
    who = f"committer Ada <ada@example.com> {PINNED['GIT_COMMITTER_DATE']}\n".encode()
    stream, marks = [], {}
    for number, (branch, parents, files) in enumerate(commits, 1):
        message = f"on {branch}\n".encode()
        stream.append(b"commit refs/heads/%s\nmark :%d\n" % (branch.encode(), number))
        stream.append(who + b"data %d\n%s" % (len(message), message))
        for at, parent in enumerate(parents):
            stream.append(b"%s :%d\n" % (b"merge" if at else b"from", marks[parent]))
        stream.append(b"deleteall\n")
        for path, data in files.items():
            stream.append(b"M 100644 inline %s\n" % path.encode())
            stream.append(b"data %d\n%s\n" % (len(data), data))
        stream.append(b"\n")
        marks[branch] = number
    args = ("-c", "fastimport.unpackLimit=100000", "fast-import", "--quiet", "--force")
    pair.git(*args, cwd=pair.twin, input=b"".join(stream))
    ours, theirs = pair.scratch / ".tgit", pair.twin / ".git"
    for source in (theirs / "objects").glob("??/*"):
        target = ours / "objects" / source.parent.name / source.name
        if not target.exists():
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(source.read_bytes())
    oids = {}
    for branch, _, _ in commits:
        ref = (theirs / "refs" / "heads" / branch).read_bytes()
        (ours / "refs" / "heads" / branch).parent.mkdir(parents=True, exist_ok=True)
        (ours / "refs" / "heads" / branch).write_bytes(ref)
        oids[branch] = ref.strip().decode()
    for repo in (ours, theirs):
        (repo / "HEAD").write_bytes(f"ref: refs/heads/{head}\n".encode())
    pair.stage(next(files for branch, _, files in commits if branch == head))
    return oids


def diverge(pair, base, ours, theirs, head="main", their="other"):
    """`head` and branch `their`, both one commit after `base`; `head` is checked out."""
    commits = [("base", [], base), (head, ["base"], ours), (their, ["base"], theirs)]
    return history(pair, commits, head)


def ahead(pair, base, theirs):
    """Branch `other` one commit after `main`, which is checked out."""
    return history(pair, [("main", [], base), ("other", ["main"], theirs)])


def git_side(pair, *args, cwd="."):
    """What real Git does in the twin for these tgit arguments."""
    if args[0] == "merge" and "--abort" not in args:
        args = (*ORACLE, *OPTIONS, *args[1:])
    return pair.git(*args, cwd=pair.twin / cwd, check=False)


def on_tgit(pair, *args, check=True):
    """Real Git working on .tgit, for handing a merge over between the two."""
    full = ("--git-dir=.tgit", "--work-tree=.", *args)
    return pair.git(*full, cwd=pair.scratch, check=check)


def shown(out):
    """Git's stdout with the parts tgit does differently: no diffstat, `Merge made.`"""
    lines = [
        line
        for line in out.split(b"\n")
        if not (line.startswith(b" ") and b" | " in line)
    ]
    return b"\n".join(lines).replace(b"Merge made by the 'ort' strategy.", b"Merge made.")


def read(path):
    return path.read_bytes() if path.exists() else None


def merge_files_of(repo):
    return read(repo / "MERGE_HEAD"), read(repo / "MERGE_MSG")


def assert_same(pair):
    """Branches, index, status, working files and the waiting merge are Git's."""
    ours, theirs = pair.scratch / ".tgit", pair.twin / ".git"
    assert refs(ours) == refs(theirs)
    assert (ours / "HEAD").read_bytes() == (theirs / "HEAD").read_bytes()
    stages = pair.git("ls-files", "--stage", cwd=pair.twin)
    assert ok(pair.tgit(pair.scratch, "ls-files", "--stage")) == stages
    assert work_files(pair.scratch) == work_files(pair.twin)
    assert ok(pair.tgit(pair.scratch, "status", "--porcelain")) == pair.git_status()
    assert merge_files_of(ours) == merge_files_of(theirs)
    assert locks(ours) == []
    assert not (ours / "SWITCHING").exists()


def assert_like_git(pair, *args, code=0, cwd=".", stdout=True):
    theirs = git_side(pair, *args, cwd=cwd)
    assert theirs.returncode == code, (theirs.stdout, theirs.stderr)  # the oracle half
    got, out, err = pair.tgit(pair.scratch / cwd, *args)
    assert got == code, (out, err)
    assert b"Traceback" not in err
    if stdout:
        assert out == shown(theirs.stdout)
    assert_same(pair)
    return theirs


def refused(pair, *args, cwd="."):
    """`fatal:`, 128, and the folder, index, refs and .tgit as before. Returns stderr."""
    before = snapshot(pair.scratch)
    result = pair.tgit(pair.scratch / cwd, *args)
    assert_fatal(result)
    assert snapshot(pair.scratch) == before
    return result[2]


def fsck(pair):
    on_tgit(pair, "fsck", "--strict")


def both_put(pair, files):
    """Write (bytes) or delete (None) files in both folders."""
    for root in pair.roots:
        for name, data in files.items():
            if data is None:
                (root / name).unlink()
            else:
                put(root, name, data)


def both_add(pair, *paths):
    pair.git("add", *paths, cwd=pair.twin)
    ok(pair.tgit(pair.scratch, "add", *paths))


def text(tag, **changes):
    """Twelve lines that are all different; `l3=b"x"` replaces line 3."""
    lines = [b"%s line %d" % (tag.encode(), i) for i in range(12)]
    for key, value in changes.items():
        lines[int(key[1:])] = value
    return b"".join(line + b"\n" for line in lines)


# --- already up to date, fast-forward ------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [("other",), ("--no-ff", "other"), ("other", "-m", "unused"), ("main",)],
    ids=["plain", "no-ff", "with-message", "itself"],
)
def test_already_up_to_date(args, pair):
    history(pair, [("other", [], {"a": b"1\n"}), ("main", ["other"], {"a": b"2\n"})])
    theirs = assert_like_git(pair, "merge", *args)
    assert theirs.stdout == b"Already up to date.\n"


OLD = {"a": text("a"), "gone": b"g\n", "d/e/f": b"deep\n", "keep": b"k\n"}
NEW = {"a": text("a", l1=b"new"), "keep": b"k\n", "n/bin": b"\0\xff", "empty": b""}


@pytest.mark.parametrize(
    "args, cwd",
    [(("other",), "."), (("other", "-m", "unused"), "."), (("other",), "d/e")],
    ids=["plain", "with-message", "from-a-subfolder"],
)
def test_fast_forward_matches_git(args, cwd, pair):
    before_after = (OLD, {**NEW, "d/e/f": b"deeper\n"} if cwd != "." else NEW)
    ahead(pair, *before_after)
    theirs = assert_like_git(pair, "merge", *args, cwd=cwd)
    assert theirs.stdout.startswith(b"Updating ") and b"Fast-forward" in theirs.stdout
    fsck(pair)


def test_fast_forward_keeps_unrelated_staged_and_edited_files(pair):
    ahead(pair, OLD, NEW)
    pair.stage({**OLD, "keep": b"staged\n", "extra": b"new staged\n"})
    both_put(pair, {"keep": b"edited too\n", "mine": b"untracked\n"})
    assert_like_git(pair, "merge", "other")


def test_fast_forward_on_a_detached_head(pair):
    oids = ahead(pair, OLD, NEW)
    for repo in (pair.scratch / ".tgit", pair.twin / ".git"):
        (repo / "HEAD").write_bytes(oids["main"].encode() + b"\n")
    assert_like_git(pair, "merge", "other")


def test_no_ff_makes_a_merge_commit_like_git(pair):
    ahead(pair, OLD, NEW)
    theirs = assert_like_git(pair, "merge", "--no-ff", "other")
    assert b"Merge made" in theirs.stdout
    fsck(pair)


# --- clean merges ---------------------------------------------------------------------------

CLEAN_BASE = {
    "lines": text("lines"),
    "ours-only": b"0\n",
    "theirs-only": b"1\n",
    "ours-del": b"2\n",
    "d/theirs-del": b"3\n",
    "bin": b"\0base",
}
CLEAN_OURS = {
    **{k: v for k, v in CLEAN_BASE.items() if k != "ours-del"},
    "lines": text("lines", l1=b"ours"),
    "ours-only": b"0 changed\n",
    "ours-new": b"fresh from us\n",
}
CLEAN_THEIRS = {
    **{k: v for k, v in CLEAN_BASE.items() if k != "d/theirs-del"},
    "lines": text("lines", l9=b"theirs"),
    "theirs-only": b"",
    "bin": b"\0theirs",
    "n/theirs-new": b"something else from them\n",
}


@pytest.mark.parametrize("detached", [False, True], ids=["on-a-branch", "detached"])
def test_clean_merge_gives_gits_commit(detached, pair):
    oids = diverge(pair, CLEAN_BASE, CLEAN_OURS, CLEAN_THEIRS)
    if detached:
        for repo in (pair.scratch / ".tgit", pair.twin / ".git"):
            (repo / "HEAD").write_bytes(oids["main"].encode() + b"\n")
    theirs = assert_like_git(pair, "merge", "other")
    assert b"Auto-merging lines\n" in theirs.stdout
    fsck(pair)


def test_merge_whose_tree_equals_ours(pair):
    same = {"a": b"changed by both\n"}
    diverge(pair, {"a": b"1\n"}, same, same)
    theirs = assert_like_git(pair, "merge", "other", stdout=False)
    assert theirs.stdout == b"Merge made by the 'ort' strategy.\n"
    ours = pair.scratch / ".tgit"
    ok(pair.tgit(pair.scratch, "merge", "other"))  # done: now up to date
    assert refs(ours) == refs(pair.twin / ".git")
    fsck(pair)


def test_clean_merge_keeps_unrelated_edits_and_untracked_files(pair):
    diverge(pair, CLEAN_BASE, CLEAN_OURS, CLEAN_THEIRS)
    both_put(pair, {"ours-only": b"edited\n", "mine": b"untracked\n", "n/mine": b"there too\n"})
    assert_like_git(pair, "merge", "other")


# --- conflicts ------------------------------------------------------------------------------


def side(tag, names):
    return {name: text(name, l5=tag) for name in names}


BOTH = ["both", "sp ace", "n\u00e4"]
KINDS_BASE = {
    **{name: text(name) for name in [*BOTH, "auto", "dm", "md", "quiet"]},
    "bin": b"\0base\n",
}
KINDS_OURS = {
    **KINDS_BASE,
    **side(b"ours", BOTH),
    "auto": text("auto", l1=b"ours"),
    "dm": text("dm", l5=b"ours"),
    "aa": b"added by us\n",
    "bin": b"\0ours\n",
}
del KINDS_OURS["md"]
KINDS_THEIRS = {
    **KINDS_BASE,
    **side(b"theirs", BOTH),
    "auto": text("auto", l9=b"theirs"),
    "md": text("md", l5=b"theirs"),
    "aa": b"added by them\n",
    "bin": b"\0theirs\n",
    "quiet": b"taken whole\n",
}
del KINDS_THEIRS["dm"]


@pytest.mark.parametrize(
    "extra", [(), ("-m", "my own words\n\nmore")], ids=["default-message", "with-message"]
)
def test_every_kind_of_conflict_matches_git(extra, pair):
    diverge(pair, KINDS_BASE, KINDS_OURS, KINDS_THEIRS)
    theirs = assert_like_git(pair, "merge", "other", *extra, code=1)
    for kind in (b"(add/add)", b"(content)", b"(modify/delete)", b"Cannot merge binary"):
        assert kind in theirs.stdout
    codes = {line[:2] for line in pair.git_status().splitlines()}
    assert codes >= {b"UU", b"AA", b"UD", b"DU"}
    assert (pair.scratch / ".tgit" / "MERGE_MSG").read_bytes().count(b"#\t") == 7
    fsck(pair)


# --- messages -------------------------------------------------------------------------------

MESSY = "\n\n  indented  \n\n\n\n# kept \n\n"
# name: (our branch, their branch, what to type, extra arguments, the message Git writes)
MESSAGES = {
    "main": ("main", "other", "other", (), "Merge branch 'other'"),
    "master": ("master", "other", "other", (), "Merge branch 'other'"),
    "another-branch": ("develop", "other", "other", (), "Merge branch 'other' into develop"),
    "slash": ("release/master", "feature/x", "feature/x", (),
              "Merge branch 'feature/x' into release/master"),
    "detached": (None, "other", "other", (), "Merge branch 'other' into HEAD"),
    "full-hash": ("main", "other", "{full}", (), "Merge commit '{full}'"),
    "short-hash": ("develop", "other", "{short}", (), "Merge commit '{short}' into develop"),
    "cleaned-m": ("develop", "other", "other", ("-m", MESSY), "  indented\n\n# kept"),
}  # fmt: skip


@pytest.mark.parametrize(
    "ours, theirs, typed, extra, message", MESSAGES.values(), ids=MESSAGES.keys()
)
def test_merge_message_matches_git(ours, theirs, typed, extra, message, pair):
    oids = diverge(pair, {"k": b"k"}, {"a": b"1"}, {"b": b"2"}, ours or "main", theirs)
    if ours is None:
        for repo in (pair.scratch / ".tgit", pair.twin / ".git"):
            (repo / "HEAD").write_bytes(oids["main"].encode() + b"\n")
    names = {"full": oids[theirs], "short": oids[theirs][:7]}
    assert_like_git(pair, "merge", typed.format(**names), *extra)
    stored = pair.git("cat-file", "commit", "HEAD", cwd=pair.twin)
    assert stored.split(b"\n\n", 1)[1] == message.format(**names).encode() + b"\n"


# --- refusals: nothing at all changes --------------------------------------------------------

RB = {"a": b"a\n", "b": b"b\n", "m": b"m\n", "k": b"k\n"}
RO = {**RB, "a": b"ours\n", "m": b"ours m\n"}
RT = {"a": b"a\n", "b": b"theirs\n", "k": b"k\n", "new": b"theirs new\n"}
# name: (what is staged on top of ours, what is then written, the path an error must name)
IN_THE_WAY = {
    "staged-new-unrelated": ({"x": b"x\n"}, {}, None),
    "staged-unrelated-edit": ({"k": b"staged\n"}, {}, None),
    "staged-equal-to-theirs": ({"b": b"theirs\n"}, {}, None),
    "staged-delete": ({"k": None}, {}, None),
    "edited": ({}, {"b": b"mine\n"}, b"b"),
    "untracked": ({}, {"new": b"mine\n"}, b"new"),
}


@pytest.mark.parametrize("staged, written, named", IN_THE_WAY.values(), ids=IN_THE_WAY.keys())
def test_merge_refuses_to_lose_work(staged, written, named, pair):
    diverge(pair, RB, RO, RT)
    index = {k: v for k, v in {**RO, **staged}.items() if v is not None}
    pair.stage(index, {**index, **written})
    before = work_files(pair.twin)
    assert git_side(pair, "merge", "other").returncode != 0
    assert work_files(pair.twin) == before
    err = refused(pair, "merge", "other")
    if named:
        assert named in err.split()


def test_tgit_rule_an_edit_on_a_modify_delete_path_is_refused(pair):
    """Git goes on and keeps the edit, but `--abort` could then lose it."""
    diverge(pair, RB, RO, RT)
    pair.stage(RO, {**RO, "m": b"mine\n"})
    theirs = git_side(pair, "merge", "other")
    assert theirs.returncode == 1 and (pair.twin / "m").read_bytes() == b"mine\n"
    assert b"m" in refused(pair, "merge", "other").split()


def test_tgit_rule_merge_into_an_unborn_branch_is_refused(pair):
    history(pair, [("main", [], {"a": b"a\n"})])
    (pair.scratch / ".tgit" / "HEAD").write_bytes(b"ref: refs/heads/fresh\n")
    (pair.scratch / "a").unlink()
    (pair.scratch / ".tgit" / "index").unlink()
    refused(pair, "merge", "main")


def test_merge_of_unrelated_histories_is_refused(pair):
    history(pair, [("other", [], {"b": b"b\n"}), ("main", [], {"a": b"a\n"})])
    theirs = git_side(pair, "merge", "other")
    assert theirs.returncode == 128 and b"refusing to merge unrelated histories" in theirs.stderr
    assert b"refusing to merge unrelated histories" in refused(pair, "merge", "other")


def test_tgit_rule_two_merge_bases_are_refused(pair):
    history(
        pair,
        [
            ("base", [], {"k": b"k\n"}),
            ("x", ["base"], {"k": b"k\n", "x": b"x\n"}),
            ("y", ["base"], {"k": b"k\n", "y": b"y\n"}),
            ("main", ["x", "y"], {"k": b"k\n", "x": b"x\n", "y": b"y\n"}),
            ("other", ["y", "x"], {"k": b"k2\n", "x": b"x\n", "y": b"y\n"}),
        ],
    )
    assert len(pair.git("merge-base", "--all", "main", "other", cwd=pair.twin).split()) == 2
    err = refused(pair, "merge", "other")
    assert b" 2 " in err or b"two" in err.lower(), err


def test_tgit_rule_a_file_against_a_folder_is_refused(pair):
    diverge(pair, {"k": b"k\n"}, {"k": b"k\n", "a/x": b"1\n"}, {"k": b"k\n", "a": b"2\n"})
    assert git_side(pair, "merge", "other").returncode == 1  # Git renames one out of the way
    refused(pair, "merge", "other")


def test_merge_of_an_unknown_name_is_refused(pair):
    history(pair, [("main", [], {"a": b"a\n"})])
    assert git_side(pair, "merge", "nosuch").returncode != 0
    assert b"nosuch" in refused(pair, "merge", "nosuch")


def test_clean_merge_without_an_identity_changes_nothing(pair, monkeypatch):
    diverge(pair, RB, RO, {**RB, "b": b"theirs\n"})
    nameless = {"GIT_AUTHOR_NAME": ""}
    args = (*ORACLE, "other")  # Git fails too, though only after changing the files
    assert pair.git(*args, cwd=pair.twin, env=nameless, check=False).returncode != 0
    monkeypatch.setenv("GIT_AUTHOR_NAME", "")
    refused(pair, "merge", "other")


@pytest.mark.parametrize(
    "args", [("-m", "one", "-m", "two"), ("-m", ""), ("-m", " \n\n ")],
    ids=["tgit_rule-two-m", "empty-m", "blank-m"],
)  # fmt: skip
def test_merge_with_an_unusable_message_changes_nothing(args, pair):
    diverge(pair, RB, RO, {**RB, "b": b"theirs\n"})
    before = snapshot(pair.scratch)
    code, out, err = pair.tgit(pair.scratch, "merge", "other", *args)
    assert code in (1, 128), err  # the design does not say which
    assert b"usage:" not in err and b"Traceback" not in err
    assert out == b""
    assert snapshot(pair.scratch) == before


def conflicted(pair):
    """A merge of `other` waiting in both repositories, started by real Git on each side.
    Also a branch `third`."""
    base = {"c": text("c"), "md": text("md"), "dm": text("dm"), "clean": b"0\n", "k": b"k\n"}
    ours = {**base, "c": text("c", l5=b"ours"), "md": text("md", l5=b"ours")}
    del ours["dm"]
    theirs = {**base, "c": text("c", l5=b"theirs"), "dm": text("dm", l5=b"theirs"),
              "clean": b"1\n"}  # fmt: skip
    del theirs["md"]
    commits = [("base", [], base), ("third", ["base"], base), ("main", ["base"], ours),
               ("other", ["base"], theirs)]  # fmt: skip
    oids = history(pair, commits)
    assert git_side(pair, "merge", "other").returncode == 1
    assert on_tgit(pair, *ORACLE, *OPTIONS, "other", check=False).returncode == 1
    return oids


@pytest.mark.parametrize("resolved", [False, True], ids=["unresolved", "resolved"])
def test_second_merge_during_a_merge_is_refused(resolved, pair):
    conflicted(pair)
    if resolved:
        both_add(pair, "c", "md", "dm")
    assert git_side(pair, "merge", "third").returncode == 128
    err = refused(pair, "merge", "third")
    assert (b"commit" if resolved else b"fix") in err, err


@pytest.mark.parametrize("resolved", [False, True], ids=["unresolved", "resolved"])
def test_tgit_rule_switch_and_checkout_refuse_during_a_merge(resolved, pair):
    oids = conflicted(pair)
    if resolved:
        both_add(pair, "c", "md", "dm")
    for args in (
        ("switch", "third"),
        ("switch", "main"),
        ("switch", "-c", "new"),
        ("checkout", "third"),
        ("checkout", oids["third"]),
        ("checkout", "-b", "new"),
        ("checkout", "HEAD"),
    ):
        err = refused(pair, *args)
        assert b"cannot switch branch while merging" in err, (args, err)


def test_a_merge_head_with_two_lines_is_fatal(pair):
    oids = conflicted(pair)
    both_add(pair, "c", "md", "dm")
    two = f"{oids['other']}\n{oids['third']}\n".encode()
    (pair.scratch / ".tgit" / "MERGE_HEAD").write_bytes(two)
    refused(pair, "commit", "--no-edit")
    refused(pair, "merge", "third")


MARKERS = {
    "a-switch": ("other", "tgit checkout other"),
    "a-merge": ("merge third", "tgit merge third"),
    "an-abort": ("merge --abort", "tgit merge --abort"),
    "a-reset": ("reset --hard " + "1" * 40, "tgit reset --hard " + "1" * 40),
}


@pytest.mark.parametrize("marker, command", MARKERS.values(), ids=MARKERS.keys())
def test_an_unfinished_operation_is_named_by_whoever_refuses(marker, command, pair):
    diverge(pair, RB, RO, RT)
    (pair.scratch / ".tgit" / "SWITCHING").write_bytes(marker.encode() + b"\n")
    wanted = f"`{command}`".encode()
    for args in (["merge", "other"], ["commit", "-m", "x"], ["add", "."]):
        if args[0] == "merge" and marker == "merge other":
            continue
        err = refused(pair, *args)
        assert wanted in err, (args, err)


def test_abort_refuses_while_a_switch_is_unfinished(pair):
    conflicted(pair)
    (pair.scratch / ".tgit" / "SWITCHING").write_bytes(b"third\n")
    assert b"`tgit checkout third`" in refused(pair, "merge", "--abort")


# --- finishing a merge -----------------------------------------------------------------------


def resolve_by(pair, how):
    if how == "editing":
        both_put(pair, {"c": b"resolved\r\n", "md": b"kept\n", "dm": b""})
        both_add(pair, "c", "md", "dm")
    elif how == "deleting":
        both_put(pair, {"c": None, "md": None, "dm": None})
        both_add(pair, "c", "md", "dm")
    else:  # markers and all
        both_add(pair, ".")


def start(pair):
    """`conflicted`, but the scratch side is merged by tgit."""
    base = {"c": text("c"), "md": text("md"), "dm": text("dm"), "clean": b"0\n", "k": b"k\n"}
    ours = {**base, "c": text("c", l5=b"ours"), "md": text("md", l5=b"ours")}
    del ours["dm"]
    theirs = {**base, "c": text("c", l5=b"theirs"), "dm": text("dm", l5=b"theirs"),
              "clean": b"1\n"}  # fmt: skip
    del theirs["md"]
    diverge(pair, base, ours, theirs)
    assert_like_git(pair, "merge", "other", code=1)
    return ours


def assert_finished(pair):
    for name in MERGE_FILES:
        assert not (pair.scratch / ".tgit" / name).exists(), name
    assert_same(pair)
    parents = pair.git("log", "-1", "--format=%P", cwd=pair.twin).split()
    assert len(parents) == 2
    fsck(pair)


DONE = ("commit", "-m", "done  \n\n\n\nbody")
FINISH = {
    "editing-no-edit": ("editing", ("commit", "--no-edit")),
    "editing-m": ("editing", DONE),
    "deleting-no-edit": ("deleting", ("commit", "--no-edit")),
    "add-dot-no-edit": ("add-dot", ("commit", "--no-edit")),
}


@pytest.mark.parametrize("how, args", FINISH.values(), ids=FINISH.keys())
def test_commit_finishes_a_merge_with_gits_hash(how, args, pair):
    start(pair)
    resolve_by(pair, how)
    assert_like_git(pair, *args)
    assert_finished(pair)


def test_a_merge_may_be_committed_with_an_unchanged_tree(pair):
    ours = {"c": b"ours\n"}
    diverge(pair, {"c": b"base\n"}, ours, {"c": b"theirs\n"})
    assert_like_git(pair, "merge", "other", code=1)
    both_put(pair, ours)
    both_add(pair, "c")
    assert_like_git(pair, "commit", "--no-edit")
    assert_finished(pair)


@pytest.mark.parametrize("args", [("--no-edit",), ("-m", "x")], ids=["no-edit", "m"])
def test_commit_is_refused_while_a_file_is_conflicted(args, pair):
    conflicted(pair)
    both_add(pair, "c", "md")  # dm is left
    assert git_side(pair, "commit", *args).returncode == 128
    assert b"dm" in refused(pair, "commit", *args).split()


def test_no_edit_without_a_merge_is_refused(pair):
    history(pair, [("main", [], {"a": b"a\n"})])
    pair.stage({"a": b"2\n"})
    refused(pair, "commit", "--no-edit")


@pytest.mark.parametrize("args", [(), ("--no-edit", "-m", "x")], ids=["neither", "both"])
def test_commit_takes_exactly_one_of_m_and_no_edit(args, pair):
    conflicted(pair)
    both_add(pair, "c", "md", "dm")
    before = snapshot(pair.scratch)
    code, out, err = pair.tgit(pair.scratch, "commit", *args)
    assert code == 2 and b"--no-edit" in err and b"unrecognized" not in err, err  # usage
    assert snapshot(pair.scratch) == before


def left_over(pair):
    """HEAD is the merge of `other` already, but MERGE_HEAD and MERGE_MSG are still there."""
    merged = {"a": b"1\n", "b": b"2\n"}
    oids = history(
        pair,
        [
            ("base", [], {"k": b"k\n"}),
            ("ours", ["base"], {"a": b"1\n"}),
            ("other", ["base"], {"b": b"2\n"}),
            ("main", ["ours", "other"], merged),
            ("third", ["base"], {"k": b"k\n", "t": b"t\n"}),
        ],
    )
    repo = pair.scratch / ".tgit"
    (repo / "MERGE_HEAD").write_bytes(oids["other"].encode() + b"\n")
    (repo / "MERGE_MSG").write_bytes(b"Merge branch 'other'\n")
    return repo


def no_merge_files(repo):
    return not any((repo / name).exists() for name in MERGE_FILES)


def test_tgit_rule_a_left_over_merge_head_gives_no_second_parent(pair):
    repo = left_over(pair)
    pair.stage({"a": b"3\n", "b": b"2\n"})
    assert git_side(pair, "commit", "-m", "next").returncode == 0  # the twin has no leftovers
    ok(pair.tgit(pair.scratch, "commit", "-m", "next"))
    assert no_merge_files(repo)
    assert_same(pair)


@pytest.mark.parametrize("args", [("switch", "third"), ("merge", "third")], ids=" ".join)
def test_tgit_rule_a_left_over_merge_head_does_not_block(args, pair):
    repo = left_over(pair)
    theirs = git_side(pair, *args)
    assert theirs.returncode == 0, theirs.stderr
    ok(pair.tgit(pair.scratch, *args))
    assert no_merge_files(repo)
    assert_same(pair)


def test_a_left_over_merge_head_does_not_follow_a_fast_forward(pair):
    """After the move it would no longer be a parent of HEAD, so it would look real."""
    oids = history(pair, [("main", [], {"a": b"1\n"}), ("side", ["main"], {"a": b"2\n"})])
    repo = left_over(pair)
    tip = refs(repo)["main"]
    newer = pair.git("commit-tree", "main^{tree}", "-p", "main", "-m", "n", cwd=pair.twin)
    on_tgit(pair, "commit-tree", "main^{tree}", "-p", "main", "-m", "n")
    for root in (repo, pair.twin / ".git"):
        (root / "refs" / "heads" / "newer").write_bytes(newer)
    assert oids and refs(repo)["main"] == tip and (repo / "MERGE_HEAD").exists()
    assert_like_git(pair, "merge", "newer")
    assert no_merge_files(repo)
    pair.stage({"a": b"3\n"})
    assert_like_git(pair, "commit", "-m", "next", stdout=False)  # one parent


@pytest.mark.parametrize("ref", ["HEAD", "refs/heads/main"])
def test_a_left_over_merge_head_does_not_follow_update_ref(ref, pair):
    repo = left_over(pair)
    back = pair.git("rev-parse", "main^1", cwd=pair.twin).strip().decode()
    ok(pair.tgit(pair.scratch, "update-ref", ref, back))
    pair.git("update-ref", ref, back, cwd=pair.twin)
    assert no_merge_files(repo)
    pair.stage({"a": b"3\n"})
    assert_like_git(pair, "commit", "-m", "next", stdout=False)  # one parent


def test_update_ref_keeps_a_merge_in_progress(pair):
    """Moving another branch, or HEAD itself, doesn't end a real merge. Neither does Git."""
    oids = conflicted(pair)
    for ref in ("refs/heads/third", "HEAD"):
        ok(pair.tgit(pair.scratch, "update-ref", ref, oids["base"]))
        pair.git("update-ref", ref, oids["base"], cwd=pair.twin)
        assert_same(pair)
        assert (pair.scratch / ".tgit" / "MERGE_HEAD").exists()


def test_tgit_rule_a_left_over_merge_head_is_not_a_merge(pair):
    left_over(pair)
    head = refs(pair.scratch / ".tgit")
    assert_fatal(pair.tgit(pair.scratch, "commit", "--no-edit"))
    assert_fatal(pair.tgit(pair.scratch, "merge", "--abort"))
    assert refs(pair.scratch / ".tgit") == head


# --- handing a merge over between tgit and Git -------------------------------------------------


def test_git_can_commit_a_merge_tgit_started(pair):
    start(pair)
    both_put(pair, {"c": b"resolved\n"})
    pair.git("add", "c", "md", "dm", cwd=pair.twin)
    on_tgit(pair, "add", "c", "md", "dm")
    pair.git("commit", "--no-edit", cwd=pair.twin)
    on_tgit(pair, "commit", "--no-edit")
    assert_finished(pair)


def test_git_can_abort_a_merge_tgit_started(pair):
    start(pair)
    pair.git("merge", "--abort", cwd=pair.twin)
    on_tgit(pair, "merge", "--abort")
    assert_same(pair)


def test_tgit_commits_a_merge_git_started(pair):
    conflicted(pair)
    both_put(pair, {"c": b"resolved\n"})
    both_add(pair, ".")
    assert_like_git(pair, "commit", "--no-edit")
    assert_finished(pair)


def test_tgit_aborts_a_merge_git_started(pair):
    conflicted(pair)
    assert_like_git(pair, "merge", "--abort")
    for name in MERGE_FILES:
        assert not (pair.scratch / ".tgit" / name).exists(), name


def tagged(pair, depth=1):
    """`main` and `other` in conflict, and an annotated tag v1 of `other` in both. With
    `depth` 2, v1 is a tag of such a tag."""
    oids = diverge(pair, {"c": b"0\n"}, {"c": b"1\n"}, {"c": b"2\n"})
    for name, of in [("v0", "other"), ("v1", "v0")] if depth == 2 else [("v1", "other")]:
        pair.git("tag", "-a", name, "-m", "tag", of, cwd=pair.twin)
        on_tgit(pair, "tag", "-a", name, "-m", "tag", of)
    assert git_side(pair, "merge", "v1").returncode == 1
    assert on_tgit(pair, *ORACLE, *OPTIONS, "v1", check=False).returncode == 1
    return oids


@pytest.mark.parametrize("depth", [1, 2], ids=["tag", "tag-of-a-tag"])
def test_tgit_commits_a_merge_git_started_from_an_annotated_tag(depth, pair):
    oids = tagged(pair, depth)
    both_put(pair, {"c": b"3\n"})
    both_add(pair, "c")
    assert_like_git(pair, "commit", "-m", "x", stdout=False)
    parents = pair.git("log", "-1", "--format=%P", cwd=pair.twin).decode().split()
    assert parents == [oids["main"], oids["other"]]  # the commit, not the tag
    assert_finished(pair)


def test_tgit_aborts_a_merge_git_started_from_an_annotated_tag(pair):
    tagged(pair)
    assert_like_git(pair, "merge", "--abort")
    assert no_merge_files(pair.scratch / ".tgit")


@pytest.mark.parametrize("what", ["missing", "blob", "tree"])
def test_a_merge_head_that_is_not_a_commit_is_fatal(what, pair):
    conflicted(pair)
    both_add(pair, "c", "md", "dm")
    names = {"missing": "1" * 40, "blob": hash_object("blob", b"k\n")}
    names["tree"] = on_tgit(pair, "rev-parse", "HEAD^{tree}").strip().decode()
    (pair.scratch / ".tgit" / "MERGE_HEAD").write_bytes(names[what].encode() + b"\n")
    refused(pair, "commit", "-m", "x")
    refused(pair, "merge", "--abort")
    refused(pair, "reset", "--hard", "other")  # found before the first change
    ok(pair.tgit(pair.scratch, "reset", "--hard", "HEAD"))  # the way out
    assert no_merge_files(pair.scratch / ".tgit")


def test_tgit_rule_abort_refuses_what_git_staged_by_following_a_rename(pair):
    """tgit can't tell that edit from the user's own staged work, so it must say so."""
    base = {"a": text("a"), "f": text("f")}
    ours = {"moved": text("a"), "f": text("f", l3=b"ours")}
    theirs = {"a": text("a", l5=b"theirs"), "f": text("f", l3=b"theirs")}
    diverge(pair, base, ours, theirs)
    assert on_tgit(pair, *ORACLE, "other", check=False).returncode == 1  # renames followed
    assert (pair.scratch / "moved").read_bytes() == text("a", l5=b"theirs")
    err = refused(pair, "merge", "--abort")
    assert b"moved" in err.split() and b"tgit reset --hard HEAD" in err, err
    ok(pair.tgit(pair.scratch, "reset", "--hard", "HEAD"))
    assert work_files(pair.scratch) == ours


# --- merge --abort ---------------------------------------------------------------------------


def fix(pair, how):
    if how == "half-fixed":
        both_put(pair, {"c": b"half a fix\n"})
    elif how == "partly-added":
        both_put(pair, {"c": b"half a fix\n", "md": b"my md\n"})
        both_add(pair, "c", "md")
    elif how == "deleted":
        both_put(pair, {"c": None, "md": None})
        both_add(pair, "c", "md")
    elif how == "clean-file-removed":
        both_put(pair, {"clean": None})


HOWS = ["unresolved", "half-fixed", "partly-added", "deleted", "clean-file-removed"]


@pytest.mark.parametrize("how", HOWS)
def test_abort_matches_git(how, pair):
    ours = start(pair)
    fix(pair, how)
    both_put(pair, {"k": b"unrelated edit\n", "mine": b"untracked\n"})
    theirs = assert_like_git(pair, "merge", "--abort")
    assert theirs.stdout == b""
    assert work_files(pair.scratch) == {**ours, "k": b"unrelated edit\n", "mine": b"untracked\n"}
    assert no_merge_files(pair.scratch / ".tgit")


def test_abort_keeps_what_it_throws_away_in_the_store(pair):
    start(pair)
    fix(pair, "half-fixed")
    ok(pair.tgit(pair.scratch, "merge", "--abort"))
    oid = hash_object("blob", b"half a fix\n")
    assert on_tgit(pair, "cat-file", "blob", oid) == b"half a fix\n"


def test_tgit_rule_abort_keeps_unrelated_staged_files(pair):
    ours = start(pair)
    kept = {"k": b"staged edit\n", "added": b"staged new\n"}
    both_put(pair, kept)
    ok(pair.tgit(pair.scratch, "add", "k", "added"))
    ok(pair.tgit(pair.scratch, "merge", "--abort"))
    wanted = {**ours, **kept}
    assert work_files(pair.scratch) == wanted
    assert ok(pair.tgit(pair.scratch, "status", "--porcelain")) == b"A  added\nM  k\n"
    assert no_merge_files(pair.scratch / ".tgit")


def test_an_old_merge_mode_does_not_make_a_tgit_merge_look_like_gits(pair):
    """A commit that is killed while it clears up a Git merge can leave MERGE_MODE."""
    start(pair)
    ok(pair.tgit(pair.scratch, "merge", "--abort"))
    repo = pair.scratch / ".tgit"
    (repo / "MERGE_MODE").write_bytes(b"")
    (repo / "MERGE_MSG").write_bytes(b"old\n")
    assert pair.tgit(pair.scratch, "merge", "other")[0] == 1
    assert not (repo / "MERGE_MODE").exists()
    put(pair.scratch, "added", b"staged new\n")
    ok(pair.tgit(pair.scratch, "add", "added"))
    ok(pair.tgit(pair.scratch, "merge", "--abort"))
    assert ok(pair.tgit(pair.scratch, "status", "--porcelain")) == b"A  added\n"


ABORT_BASE = {"c": text("c"), "whole": b"0\n", "lines": text("lines"), "dl": b"d\n"}
ABORT_OURS = {**ABORT_BASE, "c": text("c", l5=b"ours"), "lines": text("lines", l1=b"ours")}
ABORT_THEIRS = {
    "c": text("c", l5=b"theirs"),
    "whole": b"1\n",
    "lines": text("lines", l9=b"theirs"),
    "added": b"theirs\n",
}
# name: (path, content, staged, whether Git refuses too)
BLOCKED = {
    "edited": ("whole", b"mine\n", False, True),
    "edited-line-merged": ("lines", b"mine\n", False, True),
    "edited-added": ("added", b"mine\n", False, True),
    "untracked-where-deleted": ("dl", b"mine\n", False, True),
    "tgit_rule-staged": ("whole", b"mine\n", True, False),
}


@pytest.mark.parametrize("path, data, staged, git_too", BLOCKED.values(), ids=BLOCKED.keys())
def test_abort_refuses_to_lose_an_edit_to_a_merged_file(path, data, staged, git_too, pair):
    diverge(pair, ABORT_BASE, ABORT_OURS, ABORT_THEIRS)
    assert_like_git(pair, "merge", "other", code=1)
    both_put(pair, {path: data})
    if staged:
        both_add(pair, path)
    if git_too:
        assert git_side(pair, "merge", "--abort").returncode == 128
    err = refused(pair, "merge", "--abort")
    assert path.encode() in err.split(), err
    assert b"tgit reset --hard HEAD" in err, err


def test_abort_without_a_merge(pair):
    history(pair, [("main", [], {"a": b"a\n"})])
    wanted = b"fatal: There is no merge to abort (MERGE_HEAD missing).\n"
    assert git_side(pair, "merge", "--abort").stderr == wanted
    assert refused(pair, "merge", "--abort") == wanted


# --- the acceptance story (brief 1.5) ----------------------------------------------------------


def test_the_story_of_three_developers_gives_gits_history(pair):
    def run(*args, **kwargs):
        assert_like_git(pair, *args, **kwargs)

    def work(branch, content):
        ok(pair.tgit(pair.scratch, "switch", "-c", branch))
        pair.git("switch", "-c", branch, cwd=pair.twin)
        save(content, f"story on {branch}")
        switch("main")

    def save(content, message):
        both_put(pair, {"clean.py": content})
        both_add(pair, ".")
        run("commit", "-m", message, stdout=False)

    def switch(branch):
        ok(pair.tgit(pair.scratch, "switch", branch))
        pair.git("switch", branch, cwd=pair.twin)

    history(pair, [("main", [], {"clean.py": text("app")})])
    work("feature/story-a", text("app", l2=b"story a"))
    work("feature/story-b", text("app", l2=b"story b"))
    work("feature/story-c", text("app", l9=b"story c"))

    run("merge", "feature/story-a")  # fast-forward
    switch("feature/story-b")
    run("merge", "main", code=1)
    both_put(pair, {"clean.py": text("app", l2=b"story a and b")})
    both_add(pair, "clean.py")
    run("commit", "--no-edit")
    switch("main")
    run("merge", "feature/story-b")  # fast-forward
    run("merge", "feature/story-c")  # a true merge of one file, without conflict
    merged = text("app", l2=b"story a and b", l9=b"story c")
    assert (pair.scratch / "clean.py").read_bytes() == merged
    fsck(pair)


# --- small random projects ----------------------------------------------------------------------


def edit_lines(rng, data, token):
    lines = data.splitlines(keepends=True)
    for number in range(rng.randint(1, 3)):
        at = rng.randrange(len(lines) + 1)
        new = b"%s %d %d\n" % (token, number, rng.randrange(10**9))
        lines[at : at + rng.choice((0, 1, 1, 2))] = [new] if rng.random() < 0.8 else []
    return b"".join(lines)


def random_side(rng, base, token):
    files = {}
    for name, data in base.items():
        roll = rng.random()
        if roll < 0.04:
            continue
        files[name] = edit_lines(rng, data, token) if roll < 0.40 else data
    for name in ("new1", "d/new2"):
        roll = rng.random()
        if roll < 0.12:
            files[name] = b"".join(b"%s %s %d\n" % (token, name.encode(), i) for i in range(4))
        elif roll < 0.18:
            files[name] = b"the same %s on both sides\n" % name.encode()
    return files


def test_random_merges_agree_with_git(git, tgit, tmp_path):
    rng = random.Random(20261223)
    template = tmp_path / "template"
    (template / "scratch").mkdir(parents=True)
    pair = Pair(git, tgit, template / "scratch", template / "twin")
    seen = {0: 0, 1: 0}
    for number in range(10):
        here = tmp_path / str(number)
        shutil.copytree(template, here)
        pair.scratch, pair.twin = here / "scratch", here / "twin"
        pair.roots = (pair.scratch, pair.twin)
        base = {name: text(name) for name in ("f0", "f1", "d/f2", "d/e/f3")}
        ours, theirs = random_side(rng, base, b"ours"), random_side(rng, base, b"theirs")
        diverge(pair, base, ours, theirs)
        expected = git_side(pair, "merge", "other")
        assert expected.returncode in (0, 1), (number, expected.stderr)
        code, out, err = pair.tgit(pair.scratch, "merge", "other")
        assert code == expected.returncode, (number, out, err)
        assert_same(pair)
        seen[code] += 1
    assert seen[0] >= 3 and seen[1] >= 3, seen
