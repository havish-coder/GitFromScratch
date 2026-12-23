"""M1 piece 2: `write-tree` and `cat-file` on trees, checked against real Git."""

import os
import sys

import pytest

from conftest import PINNED
from tgit.cli import main
from tgit.objects import write_object

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

NESTED = {
    "readme.txt": b"hello\n",
    "src/app.py": b"print(1)\n",
    "src/pkg/deep/data.bin": bytes(range(256)),
    "docs/empty.txt": b"",
}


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


def make_files(root, files):
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def git_tree(git, folder, files):
    """Git's answer, built in its own folder so it never sees .tgit."""
    folder.mkdir(exist_ok=True)
    make_files(folder, files)
    git("init", "-q", cwd=folder)
    git("add", "-A", "-f", cwd=folder)
    return git("write-tree", cwd=folder).strip().decode()


def tgit_tree(tgit, root):
    ok(tgit(root, "init"))
    ok(tgit(root, "add", "."))
    out = ok(tgit(root, "write-tree"))
    assert out.endswith(b"\n")
    return out.strip().decode()


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(NESTED, id="nested-folders"),
        pytest.param(
            {"foo0": b"0", "foo/x": b"x", "foo.txt": b"t", "foo-bar": b"b"},
            id="folder-sorts-as-if-ending-in-slash",
        ),
        pytest.param(
            {"a.txt": b"a", "B.txt": b"B", "é.txt": b"e", "日本/名前.txt": b"n", "z": b"z"},
            id="case-and-non-english-names",
        ),
        pytest.param({"dos.txt": b"one\r\ntwo\r\n"}, id="crlf-kept"),
        pytest.param(
            {".gitignore": b"*.log\n", "debug.log": b"still stored\n"},
            id="gitignore-is-not-obeyed",
        ),
    ],
)
def test_write_tree_hash_matches_git(files, git, scratch, tmp_path, tgit):
    expected = git_tree(git, tmp_path / "oracle", files)
    make_files(scratch, files)
    assert tgit_tree(tgit, scratch) == expected


def test_empty_folders_are_left_out(git, scratch, tmp_path, tgit):
    oracle = tmp_path / "oracle"
    (oracle / "empty").mkdir(parents=True)
    expected = git_tree(git, oracle, {"keep/file": b"k"})
    make_files(scratch, {"keep/file": b"k"})
    (scratch / "empty").mkdir()
    (scratch / "only" / "empty" / "folders").mkdir(parents=True)
    (scratch / "keep" / "empty").mkdir()
    assert tgit_tree(tgit, scratch) == expected


@pytest.mark.parametrize("with_index", [True, False], ids=["empty-index", "no-index-file"])
def test_empty_root_gives_the_empty_tree_and_stores_it(with_index, git, scratch, tgit):
    (scratch / "nothing" / "here").mkdir(parents=True)
    if with_index:
        assert tgit_tree(tgit, scratch) == EMPTY_TREE
    else:
        (scratch / "never-added").write_bytes(b"n")
        ok(tgit(scratch, "init"))
        assert ok(tgit(scratch, "write-tree")) == EMPTY_TREE.encode() + b"\n"
    assert git("--git-dir=.tgit", "count-objects", cwd=scratch).startswith(b"1 objects")
    assert ok(tgit(scratch, "cat-file", "-p", EMPTY_TREE)) == b""


def test_dot_git_and_dot_tgit_without_a_head_are_skipped_at_any_level(git, scratch, tmp_path, tgit):
    expected = git_tree(git, tmp_path / "oracle", {"a": b"a", "sub/b": b"b"})
    make_files(
        scratch,
        {
            "a": b"a",
            "sub/b": b"b",
            "sub/.git/config": b"no",
            "sub/.tgit/config": b"no",
            "sub/deeper/.git": b"no",
        },
    )
    assert tgit_tree(tgit, scratch) == expected


def test_write_tree_from_a_subfolder_stores_the_whole_repo(git, scratch, tmp_path, tgit):
    expected = git_tree(git, tmp_path / "oracle", NESTED)
    make_files(scratch, NESTED)
    ok(tgit(scratch, "init"))
    ok(tgit(scratch, "add", "."))
    out = ok(tgit(scratch / "src" / "pkg", "write-tree"))
    assert out == expected.encode() + b"\n"


def test_identical_files_share_one_blob_and_git_fsck_passes(git, scratch, tgit):
    make_files(
        scratch,
        {"one/same": b"same\n", "one/a": b"a", "two/same": b"same\n", "two/b": b"b"},
    )
    root = tgit_tree(tgit, scratch)
    listing = git("--git-dir=.tgit", "ls-tree", "-r", "-t", root, cwd=scratch)
    hashes = {line.split()[2] for line in listing.splitlines()}
    count = git("--git-dir=.tgit", "count-objects", cwd=scratch).split()[0]
    assert int(count) == len(hashes) + 1  # + the root tree; "same" counted once
    specs = "".join(f"{h.decode()}\n" for h in hashes).encode()
    checked = git("--git-dir=.tgit", "cat-file", "--batch-check", input=specs, cwd=scratch)
    assert b"missing" not in checked
    git("--git-dir=.tgit", "fsck", cwd=scratch)  # raises unless exit 0


def test_cat_file_on_a_tree_written_by_tgit_matches_git(git, scratch, tgit):
    make_files(scratch, NESTED)
    root = tgit_tree(tgit, scratch)
    for flag in ("-t", "-s", "-p"):
        expected = git("--git-dir=.tgit", "cat-file", flag, root, cwd=scratch)
        assert ok(tgit(scratch, "cat-file", flag, root)) == expected


def test_cat_file_reads_a_tree_written_by_git(git, scratch, tmp_path, tgit):
    oracle = tmp_path / "oracle"
    make_files(oracle, NESTED)
    ok(tgit(scratch, "init"))
    store = ("--git-dir=.tgit", f"--work-tree={oracle}")
    git(*store, "add", "-A", cwd=scratch)
    root = git(*store, "write-tree", cwd=scratch).strip().decode()
    for flag in ("-t", "-s", "-p"):
        expected = git("--git-dir=.tgit", "cat-file", flag, root, cwd=scratch)
        assert ok(tgit(scratch, "cat-file", flag, root)) == expected


def test_changing_a_deep_file_changes_only_the_path_to_the_root(git, scratch, tgit):
    make_files(scratch, {"a/b/file": b"old", "c/file": b"sibling"})

    def subtree_hashes(root):
        specs = (f"{root}:{p}" for p in ("a", "a/b", "c"))
        out = git("--git-dir=.tgit", "rev-parse", *specs, cwd=scratch)
        return [root, *out.decode().split()]

    before = subtree_hashes(tgit_tree(tgit, scratch))
    (scratch / "a" / "b" / "file").write_bytes(b"new")
    ok(tgit(scratch, "add", "."))
    after = subtree_hashes(ok(tgit(scratch, "write-tree")).strip().decode())

    root, a, a_b, c = (old != new for old, new in zip(before, after))
    assert (root, a, a_b, c) == (True, True, True, False)


def test_add_refuses_a_symlink(scratch, tgit):
    (scratch / "target").write_bytes(b"t")
    try:
        os.symlink("target", scratch / "link")
    except OSError:
        pytest.skip("this OS account may not create symlinks")
    ok(tgit(scratch, "init"))
    assert_fatal(tgit(scratch, "add", "."))


@pytest.mark.parametrize(
    "args", [["write-tree"], ["add", "file"], ["ls-files"]], ids=["write-tree", "add", "ls-files"]
)
def test_index_commands_outside_a_repo_are_fatal(args, scratch, tgit):
    (scratch / "file").write_bytes(b"f")
    assert_fatal(tgit(scratch, *args))
    assert not (scratch / ".tgit").exists()


# --- crafted trees ------------------------------------------------------------

SOME_OID = bytes.fromhex(EMPTY_TREE)


def crafted_tree(tgit, scratch, entry):
    """Store a tree with one hand-made "<mode> <name>" entry."""
    ok(tgit(scratch, "init"))
    return write_object(scratch / ".tgit", "tree", entry + b"\x00" + SOME_OID)


@pytest.mark.parametrize("entry", [b"040000 d", b"40000 d"], ids=["padded", "canonical"])
def test_cat_file_shows_a_folder_mode_as_git_does(entry, git, scratch, tgit):
    oid = crafted_tree(tgit, scratch, entry)
    expected = git("--git-dir=.tgit", "cat-file", "-p", oid, cwd=scratch)
    assert ok(tgit(scratch, "cat-file", "-p", oid)) == expected


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(b"10x644 f", id="letter-in-mode"),
        pytest.param(b"100648 f", id="digit-8-in-mode"),
        pytest.param(b"+100644 f", id="sign-in-mode"),
        pytest.param(b"0o100644 f", id="python-octal-prefix"),
        pytest.param(b" f", id="empty-mode"),
        pytest.param(b"100644 ", id="empty-name"),
    ],
)
def test_cat_file_rejects_a_malformed_tree_entry(entry, git, scratch, tgit):
    oid = crafted_tree(tgit, scratch, entry)
    theirs = git("--git-dir=.tgit", "cat-file", "-p", oid, cwd=scratch, check=False)
    assert theirs.returncode == 128
    assert_fatal(tgit(scratch, "cat-file", "-p", oid))


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
def test_add_refuses_a_junction(scratch, tmp_path, tgit):
    import _winapi

    target = tmp_path / "outside"
    target.mkdir()
    (target / "file").write_bytes(b"not part of the repo")
    ok(tgit(scratch, "init"))
    _winapi.CreateJunction(str(target), str(scratch / "junction"))
    assert_fatal(tgit(scratch, "add", "."))
