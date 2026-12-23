"""M1 piece 3: `commit-tree` and `cat-file` on commits, checked against real Git."""

import os
import time
from datetime import datetime

import pytest

import tgit.objects as objects
from conftest import PINNED
from tgit.cli import main

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MISSING = "1234567890123456789012345678901234567890"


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


def ok(result):
    code, out, err = result
    assert code == 0, err
    return out


def assert_fatal(result):
    code, out, err = result
    assert code == 128, err
    assert out == b""
    assert err.startswith(b"fatal: "), err
    assert b"Traceback" not in err


def new_repo(tgit, git, scratch):
    """`tgit init`, then let Git store the empty tree so only commit-tree is under test."""
    ok(tgit(scratch, "init"))
    out = git("--git-dir=.tgit", "hash-object", "-w", "-t", "tree", "--stdin", input=b"", cwd=scratch)
    return out.strip().decode()


def git_commit(git, scratch, *args, env=None):
    # input=b"": with `-m ""` real Git reads the message from stdin instead.
    out = git("--git-dir=.tgit", "commit-tree", *args, input=b"", cwd=scratch, env=env)
    return out.strip().decode()


def tgit_commit(tgit, scratch, *args):
    out = ok(tgit(scratch, "commit-tree", *args))
    assert len(out) == 41 and out.endswith(b"\n"), out
    return out.strip().decode()


def assert_same_as_git(git, scratch, tgit, *args, env=None):
    """tgit goes first: Git writing the same object earlier would hide a missing write."""
    mine = tgit_commit(tgit, scratch, *args)
    body = git("--git-dir=.tgit", "cat-file", "commit", mine, cwd=scratch)
    assert mine == git_commit(git, scratch, *args, env=env)
    return mine, body


def test_known_commit_hash(git, scratch, tgit):
    tree = new_repo(tgit, git, scratch)
    assert tree == EMPTY_TREE
    mine, _ = assert_same_as_git(git, scratch, tgit, tree, "-m", "m")
    assert mine == "c85fe636158aa6388393452370785e44b0f6f668"


@pytest.mark.parametrize(
    "message",
    [
        pytest.param("no newline", id="newline-added"),
        pytest.param("has newline\n", id="newline-kept"),
        pytest.param("", id="empty"),
        pytest.param("subject\n\nbody line 1\nbody line 2", id="multi-line"),
        pytest.param("héllo 日本語", id="non-english"),
    ],
)
def test_commit_message_bytes_match_git(message, git, scratch, tgit):
    tree = new_repo(tgit, git, scratch)
    assert_same_as_git(git, scratch, tgit, tree, "-m", message)


def test_commits_with_one_and_two_parents_match_git(git, scratch, tgit):
    tree = new_repo(tgit, git, scratch)
    a = git_commit(git, scratch, tree, "-m", "a")
    b = git_commit(git, scratch, tree, "-m", "b")

    assert_same_as_git(git, scratch, tgit, tree, "-p", a, "-m", "one")
    _, ab = assert_same_as_git(git, scratch, tgit, tree, "-p", a, "-p", b, "-m", "two")
    _, ba = assert_same_as_git(git, scratch, tgit, tree, "-p", b, "-p", a, "-m", "two")
    assert ab != ba  # parent order is kept, not sorted


def test_repeated_parent_is_recorded_once_and_reported(git, scratch, tgit):
    tree = new_repo(tgit, git, scratch)
    a = git_commit(git, scratch, tree, "-m", "a")
    args = ("commit-tree", tree, "-p", a, "-p", a, "-m", "dup")

    code, out, err = tgit(scratch, *args)
    assert code == 0, err
    assert err.replace(b"\r\n", b"\n") == f"error: duplicate parent {a} ignored\n".encode()
    mine = out.strip().decode()
    body = git("--git-dir=.tgit", "cat-file", "commit", mine, cwd=scratch)
    assert body.count(b"parent ") == 1
    assert mine == git_commit(git, scratch, *args[1:])


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param(
            {
                "GIT_AUTHOR_DATE": "1700000000 +0530",
                "GIT_COMMITTER_DATE": "1700003600 -0330",
            },
            id="timezones",
        ),
        pytest.param(
            {
                "GIT_AUTHOR_NAME": "Zoë 山田",
                "GIT_AUTHOR_EMAIL": "zoe@example.com",
                "GIT_COMMITTER_NAME": "Grace Hopper",
                "GIT_COMMITTER_EMAIL": "grace@example.com",
                "GIT_COMMITTER_DATE": "1800000000 +0100",
            },
            id="author-differs-from-committer",
        ),
    ],
)
def test_identity_and_dates_match_git(changes, git, scratch, tgit, monkeypatch):
    tree = new_repo(tgit, git, scratch)
    for key, value in changes.items():
        monkeypatch.setenv(key, value)
    assert_same_as_git(git, scratch, tgit, tree, "-m", "who and when", env=changes)


def test_missing_date_means_now_in_the_local_timezone(git, scratch, tgit, monkeypatch):
    tree = new_repo(tgit, git, scratch)
    monkeypatch.delenv("GIT_AUTHOR_DATE")
    monkeypatch.delenv("GIT_COMMITTER_DATE")

    start = int(time.time())
    mine = tgit_commit(tgit, scratch, tree, "-m", "now")
    end = int(time.time())

    body = git("--git-dir=.tgit", "cat-file", "commit", mine, cwd=scratch)
    offset = datetime.now().astimezone().strftime("%z").encode()
    people = [l for l in body.splitlines() if l.startswith((b"author ", b"committer "))]
    assert len(people) == 2
    for line in people:
        seconds, zone = line.split()[-2:]
        assert start - 1 <= int(seconds) <= end + 1
        assert zone == offset


def test_cat_file_on_a_commit_matches_git(git, scratch, tgit):
    tree = new_repo(tgit, git, scratch)
    parent = git_commit(git, scratch, tree, "-m", "parent")
    mine = tgit_commit(tgit, scratch, tree, "-p", parent, "-m", "héllo\n\nbody")
    for flag in ("-t", "-s", "-p"):
        expected = git("--git-dir=.tgit", "cat-file", flag, mine, cwd=scratch)
        assert ok(tgit(scratch, "cat-file", flag, mine)) == expected


def test_git_log_walks_a_chain_made_by_tgit(git, scratch, tgit):
    tree = new_repo(tgit, git, scratch)
    tip = tgit_commit(tgit, scratch, tree, "-m", "first")
    for message in ("second", "third"):
        tip = tgit_commit(tgit, scratch, tree, "-p", tip, "-m", message)
    log = git("--git-dir=.tgit", "log", "--format=%s", tip, cwd=scratch)
    assert log == b"third\nsecond\nfirst\n"


def test_init_write_tree_commit_tree_passes_git_fsck(git, scratch, tgit):
    ok(tgit(scratch, "init"))
    (scratch / "dir").mkdir()
    (scratch / "dir" / "data.bin").write_bytes(b"\x00\xff\r\n")
    (scratch / "empty.txt").write_bytes(b"")
    ok(tgit(scratch, "add", "."))
    tree = ok(tgit(scratch, "write-tree")).strip().decode()
    commit = tgit_commit(tgit, scratch, tree, "-m", "end to end")

    git("--git-dir=.tgit", "fsck", cwd=scratch)  # raises unless exit 0
    specs = f"{commit}^{{tree}}\n{commit}:dir/data.bin\n{commit}:empty.txt\n".encode()
    checked = git("--git-dir=.tgit", "cat-file", "--batch-check", input=specs, cwd=scratch)
    assert checked.startswith(tree.encode() + b" tree ")
    assert b"missing" not in checked


@pytest.mark.parametrize(
    "args",
    [
        pytest.param([MISSING], id="tree-does-not-exist"),
        pytest.param(["{blob}"], id="tree-is-a-blob"),
        pytest.param(["{commit}"], id="tree-is-a-commit"),
        pytest.param(["{tree}", "-p", MISSING], id="parent-does-not-exist"),
        pytest.param(["{tree}", "-p", "{tree}"], id="parent-is-a-tree"),
        pytest.param(["{tree}", "-p", "{commit}", "-p", "{blob}"], id="second-parent-is-a-blob"),
    ],
)
def test_commit_tree_rejects_wrong_objects(args, git, scratch, tgit):
    tree = new_repo(tgit, git, scratch)
    blob = git("--git-dir=.tgit", "hash-object", "-w", "--stdin", input=b"x", cwd=scratch)
    ids = {
        "tree": tree,
        "blob": blob.strip().decode(),
        "commit": git_commit(git, scratch, tree, "-m", "seed"),
    }
    args = [a.format(**ids) for a in args]
    assert_fatal(tgit(scratch, "commit-tree", *args, "-m", "no"))


@pytest.mark.parametrize(
    "variable",
    ["GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"],
)
def test_missing_identity_is_fatal(variable, git, scratch, tgit, monkeypatch):
    tree = new_repo(tgit, git, scratch)
    monkeypatch.delenv(variable)
    assert_fatal(tgit(scratch, "commit-tree", tree, "-m", "no"))


# Deliberately stricter than Git (ADR-010): real Git accepts some of these.
@pytest.mark.parametrize("variable", ["GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"])
@pytest.mark.parametrize(
    "date",
    ["yesterday", "1700000000", "2023-11-14T22:13:20+0000", "1700000000 +00:00"],
)
def test_other_date_formats_are_fatal(variable, date, git, scratch, tgit, monkeypatch):
    tree = new_repo(tgit, git, scratch)
    monkeypatch.setenv(variable, date)
    assert_fatal(tgit(scratch, "commit-tree", tree, "-m", "no"))


def test_commit_tree_outside_a_repo_is_fatal(scratch, tgit):
    assert_fatal(tgit(scratch, "commit-tree", EMPTY_TREE, "-m", "no"))
    assert not (scratch / ".tgit").exists()


# --- exactly Git's hash, or a refusal -----------------------------------------


def tiny_repo(tgit, scratch):
    """A repo holding the empty tree, made without Git, so a refusal can't be "no such tree"."""
    ok(tgit(scratch, "init"))
    return objects.write_object(scratch / ".tgit", "tree", b"")


def stored(scratch):
    return sorted(p for p in (scratch / ".tgit" / "objects").rglob("*") if p.is_file())


def assert_refused(tgit, scratch, *args):
    before = stored(scratch)
    assert_fatal(tgit(scratch, "commit-tree", *args))
    assert stored(scratch) == before


@pytest.mark.parametrize("variable", ["GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"])
@pytest.mark.parametrize(
    "date",
    [
        pytest.param("0001700000000 +0000", id="leading-zeros"),
        pytest.param("1700000000 -0000", id="minus-zero"),
        pytest.param("1700000000 -0001", id="minus-one"),  # Git swaps in the local zone
        pytest.param("1700000000 +0560", id="minutes-60"),
        pytest.param("1700000000 +1401", id="over-14-hours"),
        pytest.param("1700000000 +2500", id="hours-25"),
        pytest.param("1700000000 +9999", id="offset-9999"),
        pytest.param("9999999999999999999 +0000", id="seconds-overflow"),
    ],
)
def test_non_canonical_date_is_fatal(variable, date, scratch, tgit, monkeypatch):
    tree = tiny_repo(tgit, scratch)
    monkeypatch.setenv(variable, date)
    assert_refused(tgit, scratch, tree, "-m", "no")


@pytest.mark.parametrize(
    "date, git_date",
    [
        ("1700000000 +0530", "1700000000 +0530"),
        ("1700000000 -0330", "1700000000 -0330"),
        ("1700000000 +1400", "1700000000 +1400"),
        ("1700000000 -1200", "1700000000 -1200"),
        ("0 +0000", "@0 +0000"),  # Git only reads a tiny number as seconds with "@"
    ],
)
def test_canonical_date_gives_gits_hash(date, git_date, git, scratch, tgit, monkeypatch):
    tree = tiny_repo(tgit, scratch)
    monkeypatch.setenv("GIT_AUTHOR_DATE", date)
    monkeypatch.setenv("GIT_COMMITTER_DATE", date)
    mine = tgit_commit(tgit, scratch, tree, "-m", "when")
    env = {"GIT_AUTHOR_DATE": git_date, "GIT_COMMITTER_DATE": git_date}
    assert mine == git_commit(git, scratch, tree, "-m", "when", env=env)


# Observed on Git 2.56, one character at a time. Not ".", not DEL, not non-ASCII spaces.
TRIMMED = "".join(map(chr, range(1, 33))) + "\"',:;<>\\"


@pytest.mark.parametrize(
    "field, value",
    [
        pytest.param("NAME", " Ada", id="leading-space"),
        pytest.param("NAME", "Ada ", id="trailing-space"),
        pytest.param("NAME", "Ada,", id="comma"),
        pytest.param("NAME", "Ada;", id="semicolon"),
        pytest.param("NAME", "Ada:", id="colon"),
        pytest.param("NAME", '"Ada"', id="double-quotes"),
        pytest.param("NAME", "Ada\\", id="backslash"),
        pytest.param("NAME", "Ada Jr.", id="dot-is-kept"),
        pytest.param("NAME", "\x01Ada", id="control-character"),
        pytest.param("NAME", "\u00a0Ada\u3000", id="non-ascii-spaces-are-kept"),
        pytest.param("NAME", TRIMMED + "Ada Lovelace" + TRIMMED, id="whole-trim-set"),
        pytest.param("EMAIL", " a@b", id="email-space"),
        pytest.param("EMAIL", "a@b,", id="email-comma"),
        pytest.param("EMAIL", "<a@b>", id="email-angle-brackets"),
        pytest.param("EMAIL", TRIMMED + "a@b" + TRIMMED, id="email-whole-trim-set"),
    ],
)
def test_identity_is_trimmed_like_git(field, value, git, scratch, tgit, monkeypatch):
    tree = tiny_repo(tgit, scratch)
    env = {f"GIT_AUTHOR_{field}": value, f"GIT_COMMITTER_{field}": value}
    for key, text in env.items():
        monkeypatch.setenv(key, text)
    mine = tgit_commit(tgit, scratch, tree, "-m", "who")
    assert mine == git_commit(git, scratch, tree, "-m", "who", env=env)


@pytest.mark.parametrize("role", ["AUTHOR", "COMMITTER"])
@pytest.mark.parametrize("name", [" ", ",;:", "\"'\\", "\t\n"])
def test_name_that_trims_to_nothing_is_fatal(role, name, scratch, tgit, monkeypatch):
    tree = tiny_repo(tgit, scratch)
    monkeypatch.setenv(f"GIT_{role}_NAME", name)
    assert_refused(tgit, scratch, tree, "-m", "no")


@pytest.mark.parametrize("email", [" ", ","])
def test_email_that_trims_to_nothing_is_gits_hash_or_fatal(email, git, scratch, tgit, monkeypatch):
    tree = tiny_repo(tgit, scratch)
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", email)
    code, out, err = tgit(scratch, "commit-tree", tree, "-m", "m")
    if code:
        assert_fatal((code, out, err))
    else:
        env = {"GIT_AUTHOR_EMAIL": email}
        assert out.decode().strip() == git_commit(git, scratch, tree, "-m", "m", env=env)


# Stricter than Git, which silently deletes these characters.
@pytest.mark.parametrize("field", ["NAME", "EMAIL"])
@pytest.mark.parametrize("bad", ["<", ">", "\n"], ids=["less-than", "greater-than", "newline"])
def test_structural_character_inside_identity_is_fatal(field, bad, scratch, tgit, monkeypatch):
    tree = tiny_repo(tgit, scratch)
    monkeypatch.setenv(f"GIT_AUTHOR_{field}", f"a{bad}b")
    assert_refused(tgit, scratch, tree, "-m", "no")


def test_repeated_message_option_is_fatal_and_stores_nothing(scratch, tgit):
    tree = tiny_repo(tgit, scratch)
    assert_refused(tgit, scratch, tree, "-m", "a", "-m", "b")


@pytest.mark.parametrize(
    "minutes, text",
    [(0, "+0000"), (330, "+0530"), (-210, "-0330"), (-30, "-0030"), (840, "+1400")],
)
def test_format_offset(minutes, text):
    assert objects.format_offset(minutes) == text
