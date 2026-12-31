"""M2 piece 1: the index (`add`, `ls-files`, `write-tree`), checked against real Git.

The oracle is a "twin": a second folder with its own real .git that gets the same files and
the same `add` calls. Tests marked "tgit rule" are places where tgit is stricter than Git.
"""

import hashlib
import io
import os
import shutil
import struct
import sys
import threading
import time

import pytest

from conftest import PINNED
from tgit.cli import main
from tgit.objects import write_object

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
OLD_TIME = 1_600_000_000  # long before the index is written, so never "racy"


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


@pytest.fixture
def twin(git, tmp_path):
    folder = tmp_path / "twin"
    folder.mkdir()
    git("init", "-q", cwd=folder)
    return folder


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


def ours(git, scratch, *args):
    """Real Git reading tgit's repo, without ever rewriting the index."""
    return git(
        "--no-optional-locks", "--git-dir=.tgit", f"--work-tree={scratch}", *args, cwd=scratch
    )


def snapshot(scratch):
    index = scratch / ".tgit" / "index"
    return index.read_bytes() if index.exists() else None


def stored(scratch):
    return sorted(p for p in (scratch / ".tgit" / "objects").rglob("*") if p.is_file())


def assert_refused(tgit, scratch, *args, cwd=None):
    """Exit 128, `fatal:`, no output, index untouched, no lock left behind."""
    before = snapshot(scratch)
    assert_fatal(tgit(cwd or scratch, *args))
    assert snapshot(scratch) == before
    assert not (scratch / ".tgit" / "index.lock").exists()


# --- a small index writer and reader of our own (never tgit's) ----------------


def entry(path, oid, mode=0o100644, stage=0, flags=0, size=0, mtime=OLD_TIME):
    flags |= min(len(path), 0xFFF) | (stage << 12)
    fixed = struct.pack(
        ">10I20sH", mtime, 0, mtime, 0, 0, 0, mode, 0, 0, size, bytes.fromhex(oid), flags
    )
    total = (len(fixed) + len(path) + 8) // 8 * 8  # 1 to 8 NULs
    return (fixed + path).ljust(total, b"\0")


def build_index(*entries, version=2, extensions=b"", signature=b"DIRC", count=None):
    body = signature + struct.pack(">II", version, len(entries) if count is None else count)
    body += b"".join(entries) + extensions
    return body + hashlib.sha1(body).digest()


def extension(name, payload=b"data"):
    return name + struct.pack(">I", len(payload)) + payload


def parse_index(data):
    """{path: (stat fields, mode, size)} and whatever follows the last entry."""
    assert data[:8] == b"DIRC\0\0\0\2"
    assert data[-20:] == hashlib.sha1(data[:-20]).digest()
    entries, at = {}, 12
    for _ in range(struct.unpack(">I", data[8:12])[0]):
        fields = struct.unpack(">10I", data[at : at + 40])
        end = data.index(b"\0", at + 62)
        path = data[at + 62 : end]
        entries[path] = {
            "dev_ino_uid_gid": (fields[4], fields[5], fields[7], fields[8]),
            "mode": fields[6],
            "size": fields[9],
        }
        at += (62 + len(path) + 8) // 8 * 8
    return entries, data[at:-20]


def blob(git, scratch, data=b"content\n"):
    out = git("--git-dir=.tgit", "hash-object", "-w", "--stdin", input=data, cwd=scratch)
    return out.strip().decode()


# --- add: the same index as Git -----------------------------------------------


def write(path, data=b"x\n"):
    return ("write", path, data)


def rm(path):
    return ("rm", path, None)


def add(*args, cwd="."):
    return ("add", cwd, args)


def run_steps(steps, git, tgit, scratch, twin):
    ok(tgit(scratch, "init"))
    for kind, where, what in steps:
        if kind == "add":
            for root in (scratch, twin):
                args = [a.replace("{root}", str(root)) for a in what]
                if root == twin:
                    git("add", "-f", *args, cwd=root / where)
                else:
                    assert ok(tgit(root / where, "add", *args)) == b""
            continue
        for root in (scratch, twin):
            path = root / where
            if kind == "write":
                make_files(root, {where: what})
            elif path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()


def assert_same_index(git, tgit, scratch, twin):
    expected = git("ls-files", "--stage", cwd=twin)
    assert ok(tgit(scratch, "ls-files", "--stage")) == expected
    assert ours(git, scratch, "ls-files", "--stage") == expected
    assert ok(tgit(scratch, "write-tree")) == git("write-tree", cwd=twin)
    assert not (scratch / ".tgit" / "index.lock").exists()


TWO_FOLDERS = [write("a.txt"), write("d/x", b"dx"), write("d/e/y", b"y"), write("f/z", b"z")]

SCENARIOS = {
    "files-empty-binary-crlf": [
        write("empty", b""),
        write("bin", bytes(range(256))),
        write("dos", b"one\r\ntwo\r\n"),
        add("empty", "bin", "dos"),
    ],
    "a-folder": [*TWO_FOLDERS, add("d")],
    "dot-and-overlapping-arguments": [*TWO_FOLDERS, add("d", "d/x", ".")],
    "dot-in-a-subfolder-covers-only-it": [*TWO_FOLDERS, add(".", cwd="d")],
    "dot-dot-and-parent-paths": [
        *TWO_FOLDERS,
        add("..", cwd="d/e"),
        write("a.txt", b"new"),
        add("../../a.txt", cwd="d/e"),
        write("d/x", b"newer"),
        write("a.txt", b"newest"),
        add("d\\x", "{root}/a.txt"),  # backslash and absolute paths
    ],
    "modified-file": [write("a", b"one"), add("a"), write("a", b"two two"), add("a")],
    "deleted-file-and-folder": [*TWO_FOLDERS, add("."), rm("a.txt"), rm("d"), add("a.txt", "d")],
    "deleted-seen-by-dot-in-subfolder": [
        *TWO_FOLDERS,
        add("."),
        rm("a.txt"),
        rm("d/x"),
        add(".", cwd="d"),
    ],
    "file-becomes-folder": [write("a"), write("k"), add("."), rm("a"), write("a/b/c"), add("a/b/c")],
    "folder-becomes-file": [write("a/b/c"), write("a/d"), add("."), rm("a"), write("a"), add("a")],
    "sort-order-and-every-padding-length": [
        write("foo0"),
        write("foo/x"),
        write("foo.txt"),
        write("foo-bar"),
        *[write("n" * n) for n in range(1, 10)],
        add("."),
    ],
    "non-english-names": [write("é.txt"), write("日本/名前"), write("Z"), add(".")],
    "gitignore-is-not-obeyed": [write(".gitignore", b"*.log\n"), write("d.log"), add(".")],
}


@pytest.mark.parametrize("steps", SCENARIOS.values(), ids=SCENARIOS.keys())
def test_add_gives_the_same_index_as_git(steps, git, tgit, scratch, twin):
    run_steps(steps, git, tgit, scratch, twin)
    assert_same_index(git, tgit, scratch, twin)


def test_add_of_an_empty_folder_adds_nothing(git, tgit, scratch, twin):
    (scratch / "empty").mkdir()
    (twin / "empty").mkdir()
    run_steps([add("empty")], git, tgit, scratch, twin)
    assert_same_index(git, tgit, scratch, twin)


def test_a_gitdir_file_at_the_repo_root_is_just_skipped(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    make_files(scratch, {".git": b"gitdir: elsewhere\n", "a": b"a"})
    ok(tgit(scratch, "add", "."))
    assert ok(tgit(scratch, "ls-files")) == b"a\n"


# --- the index file tgit writes -----------------------------------------------


def test_index_written_by_tgit_passes_git_fsck(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    make_files(scratch, {"a": b"a", "d/b": b"bb", "future": b"f"})
    os.utime(scratch / "future", (5_000_000_000, 5_000_000_000))  # does not fit in 32 bits
    ok(tgit(scratch, "add", "."))
    assert ours(git, scratch, "ls-files", "--stage") == ok(tgit(scratch, "ls-files", "-s"))
    ours(git, scratch, "fsck", "--strict")


def test_index_fields_new_entries_keep_size_and_carried_ones_get_zero(tgit, scratch):
    """tgit rule (rulings 3 and 6.2): no extensions, zeroed device fields."""
    ok(tgit(scratch, "init"))
    make_files(scratch, {"old": b"12345", "new": b"1234567"})
    ok(tgit(scratch, "add", "old"))
    assert parse_index(snapshot(scratch))[0][b"old"]["size"] == 5
    ok(tgit(scratch, "add", "new"))
    entries, extensions = parse_index(snapshot(scratch))
    assert extensions == b""
    assert {path: e["size"] for path, e in entries.items()} == {b"new": 7, b"old": 0}
    for e in entries.values():
        assert e["dev_ino_uid_gid"] == (0, 0, 0, 0)
        assert e["mode"] == 0o100644


def test_git_status_still_sees_an_edit_after_the_index_is_rewritten(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    make_files(scratch, {"a": b"first", "c": b"untouched"})
    os.utime(scratch / "a", (OLD_TIME, OLD_TIME))
    ok(tgit(scratch, "add", "a", "c"))
    (scratch / "a").write_bytes(b"SECND")  # same size, then the same mtime again
    os.utime(scratch / "a", (OLD_TIME, OLD_TIME))
    make_files(scratch, {"b": b"b"})
    ok(tgit(scratch, "add", "b"))
    assert ours(git, scratch, "status", "--porcelain", "-uno") == b"AM a\nA  b\nA  c\n"


def test_a_5000_byte_name_is_read_and_carried_over(git, tgit, scratch):
    """Longer than the 12-bit length field. No such file can exist on disk here."""
    ok(tgit(scratch, "init"))
    long_name = b"/".join([b"d" * 99] * 50)
    (scratch / ".tgit" / "index").write_bytes(build_index(entry(long_name, blob(git, scratch))))
    assert ok(tgit(scratch, "ls-files", "-s")) == ours(git, scratch, "ls-files", "--stage")
    make_files(scratch, {"other": b"o"})
    ok(tgit(scratch, "add", "other"))
    listing = ours(git, scratch, "ls-files", "--stage")
    assert long_name + b"\n" in listing and b"other\n" in listing
    ours(git, scratch, "fsck", "--strict")


# --- reading indexes tgit did not write ---------------------------------------


def test_tgit_reads_an_index_written_by_git(git, tgit, scratch, twin):
    make_files(twin, {"a": b"a", "d/b": b"b", "d/e/c": b"c"})
    git("add", ".", cwd=twin)
    tree = git("write-tree", cwd=twin)  # also adds the TREE extension
    ok(tgit(scratch, "init"))
    shutil.copytree(twin / ".git" / "objects", scratch / ".tgit" / "objects", dirs_exist_ok=True)
    shutil.copyfile(twin / ".git" / "index", scratch / ".tgit" / "index")
    assert snapshot(scratch).startswith(b"DIRC\0\0\0\2") and b"TREE" in snapshot(scratch)

    assert ok(tgit(scratch, "ls-files", "--stage")) == git("ls-files", "--stage", cwd=twin)
    assert ok(tgit(scratch, "write-tree")) == tree  # the working folder is empty


@pytest.mark.parametrize(
    "extensions", [b"", extension(b"ABCD")], ids=["plain", "unknown-uppercase-extension"]
)
def test_tgit_reads_a_hand_built_index_as_git_does(extensions, git, tgit, scratch):
    """Also proves the builder used for the damaged indexes below makes a valid file."""
    ok(tgit(scratch, "init"))
    oid = blob(git, scratch)
    data = build_index(entry(b"a-b", oid), entry(b"a/x", oid), extensions=extensions)
    (scratch / ".tgit" / "index").write_bytes(data)
    code, out, err = tgit(scratch, "ls-files", "--stage")
    assert (code, err) == (0, b"")
    assert out == ours(git, scratch, "ls-files", "--stage")
    ours(git, scratch, "fsck", "--strict")


def one(oid, path=b"f", **fields):
    return build_index(entry(path, oid, **fields))


DAMAGE = {
    "bad-checksum": lambda o: one(o)[:-1] + bytes([one(o)[-1] ^ 1]),
    "zero-checksum": lambda o: one(o)[:-20] + bytes(20),
    "truncated": lambda o: one(o)[:40],
    "empty-file": lambda o: b"",
    "version-4": lambda o: build_index(entry(b"f", o), version=4),
    "lowercase-extension": lambda o: build_index(entry(b"f", o), extensions=extension(b"abcd")),
    "wrong-order": lambda o: build_index(entry(b"g", o), entry(b"f", o)),
    "duplicate": lambda o: build_index(entry(b"f", o), entry(b"f", o)),
    "file-and-folder": lambda o: build_index(entry(b"a", o), entry(b"a-b", o), entry(b"a/x", o)),
    "assume-valid": lambda o: one(o, flags=0x8000),
    "mode-executable": lambda o: one(o, mode=0o100755),
    "path-dot-dot": lambda o: one(o, b"../f"),
    "path-dot-git": lambda o: one(o, b".git/config"),
    "path-empty-part": lambda o: one(o, b"a//b"),
    "path-backslash": lambda o: one(o, b"a\\b"),
    "path-dot-tgit": lambda o: one(o, b".tgit/x"),
    "path-git-short-name": lambda o: one(o, b"GIT~1/x"),
    "path-colon": lambda o: one(o, b"a:b"),
    "path-reserved-name": lambda o: one(o, b"con.txt"),
}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE.keys())
def test_damaged_or_unsupported_index_is_fatal(damage, git, tgit, scratch):
    """tgit rule: real Git accepts several of these."""
    ok(tgit(scratch, "init"))
    make_files(scratch, {"x": b"x"})
    (scratch / ".tgit" / "index").write_bytes(damage(blob(git, scratch)))
    for args in (["ls-files"], ["add", "x"], ["write-tree"]):
        assert_refused(tgit, scratch, *args)


# --- write-tree ---------------------------------------------------------------


def test_write_tree_uses_the_index_not_the_working_files(git, tgit, scratch, twin):
    run_steps([write("a", b"old"), write("d/b", b"b"), add(".")], git, tgit, scratch, twin)
    expected = git("write-tree", cwd=twin)
    (scratch / "a").write_bytes(b"edited after add")
    (scratch / "d" / "b").unlink()
    make_files(scratch, {"never-added": b"n"})
    assert ok(tgit(scratch, "write-tree")) == expected
    ok(tgit(scratch, "add", "."))
    assert ok(tgit(scratch, "write-tree")) != expected


def test_write_tree_with_a_missing_blob_is_fatal(git, tgit, scratch, twin):
    run_steps([write("b", b"gone"), add("b")], git, tgit, scratch, twin)
    oid = git("hash-object", "--no-filters", "b", cwd=twin).strip().decode()
    for store in (scratch / ".tgit", twin / ".git"):
        path = store / "objects" / oid[:2] / oid[2:]
        path.chmod(0o600)
        path.unlink()
    assert git("write-tree", cwd=twin, check=False).returncode == 128
    assert_refused(tgit, scratch, "write-tree")


@pytest.mark.parametrize("kind", ["tree", "commit"])
def test_write_tree_needs_every_entry_to_be_a_blob(kind, tgit, scratch):
    """tgit rule (ruling 6.10): Git accepts a tree here and writes a broken tree."""
    ok(tgit(scratch, "init"))
    oid = write_object(scratch / ".tgit", kind, b"")
    (scratch / ".tgit" / "index").write_bytes(one(oid))
    assert_refused(tgit, scratch, "write-tree")


# --- ls-files -----------------------------------------------------------------


@pytest.mark.parametrize("folder", [".", "sub", "untracked"])
def test_ls_files_matches_git(folder, git, tgit, scratch, twin):
    files = [
        write(name)
        for name in ("top", "é.txt", "del\x7f", "it's here", "sub/b", "sub/日本", "sub/deeper/c")
    ]
    run_steps([*files, add(".")], git, tgit, scratch, twin)
    for root in (scratch, twin):
        (root / "untracked").mkdir()
    for flags in ([], ["--stage"]):
        expected = git("ls-files", *flags, cwd=twin / folder)
        assert ok(tgit(scratch / folder, "ls-files", *flags)) == expected


def test_ls_files_without_an_index_prints_nothing(git, tgit, scratch, twin):
    ok(tgit(scratch, "init"))
    assert ok(tgit(scratch, "ls-files")) == git("ls-files", cwd=twin) == b""


# --- add: refusals ------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["good", "nope"], id="one-bad-path-among-good"),
        pytest.param(["good", "../outside"], id="outside-the-repo"),
        pytest.param([""], id="empty-string"),
        pytest.param(["gone"], id="deletion-already-recorded"),
    ],
)
def test_add_refuses_what_git_refuses(args, git, tgit, scratch, twin, tmp_path):
    (tmp_path / "outside").write_bytes(b"o")
    run_steps(
        [write("seed"), write("gone"), add("."), rm("gone"), add("gone"), write("good", b"g")],
        git,
        tgit,
        scratch,
        twin,
    )
    assert git("add", *args, cwd=twin, check=False).returncode == 128
    before = stored(scratch)
    assert_refused(tgit, scratch, "add", *args)
    assert stored(scratch) == before  # nothing is hashed until every argument is checked


@pytest.mark.parametrize(
    "args",
    [
        pytest.param([], id="no-arguments"),
        pytest.param(["a.txt/"], id="slash-after-a-file"),
        pytest.param(["readme"], id="wrong-case"),
        pytest.param(["a.txt."], id="trailing-dot-alias"),
        pytest.param(["a.txt::$DATA"], id="stream-alias"),
        pytest.param([".tgit/HEAD"], id="inside-dot-tgit"),
        pytest.param([".git/config"], id="inside-dot-git"),
        pytest.param(["[ab].txt"], id="bracket-pattern"),
        pytest.param(["d/git~1"], id="name-git-rejects"),
    ],
)
def test_add_refuses_by_tgit_rule(args, tgit, scratch):
    """tgit rule: Git silently does nothing, or expands a pattern, for most of these."""
    ok(tgit(scratch, "init"))
    make_files(scratch, {"seed": b"s"})
    ok(tgit(scratch, "add", "seed"))
    make_files(
        scratch,
        {
            "a.txt": b"a",
            "README": b"r",
            ".git/config": b"c",
            "[ab].txt": b"literal",
            "d/git~1": b"g",  # in the root this name is the 8.3 alias of .git
        },
    )
    assert_refused(tgit, scratch, "add", *args)


@pytest.mark.skipif(sys.platform != "win32", reason="8.3 names exist only on Windows")
def test_add_refuses_a_short_8_3_name(tgit, scratch):
    import ctypes

    ok(tgit(scratch, "init"))
    make_files(scratch, {"averylongfilename.txt": b"a"})
    buffer = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(
        str(scratch / "averylongfilename.txt"), buffer, len(buffer)
    )
    short = os.path.basename(buffer.value)
    if short.lower() in ("", "averylongfilename.txt"):
        pytest.skip("8.3 names are turned off on this volume")
    assert_refused(tgit, scratch, "add", short)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
def test_add_refuses_a_path_through_a_junction(tgit, scratch, tmp_path):
    import _winapi

    make_files(tmp_path / "outside", {"file": b"not part of the repo"})
    ok(tgit(scratch, "init"))
    _winapi.CreateJunction(str(tmp_path / "outside"), str(scratch / "junction"))
    assert_refused(tgit, scratch, "add", "junction/file")


@pytest.mark.parametrize(
    "marker, data, arg",
    [
        pytest.param("sub/.git/HEAD", b"ref: refs/heads/main\n", ".", id="dot-git"),
        pytest.param("sub/.tgit/HEAD", b"ref: refs/heads/main\n", "sub/f", id="dot-tgit"),
        pytest.param("sub/.git", b"gitdir: ../elsewhere\n", ".", id="gitdir-file"),
    ],
)
def test_add_refuses_a_nested_repository(marker, data, arg, tgit, scratch):
    ok(tgit(scratch, "init"))
    make_files(scratch, {"seed": b"s"})
    ok(tgit(scratch, "add", "seed"))
    make_files(scratch, {marker: data, "sub/f": b"f"})
    assert_refused(tgit, scratch, "add", arg)


@pytest.mark.parametrize(
    "before, old, new, after, arg",
    [
        pytest.param("README", "README", "readme", "readme", ".", id="file-renamed"),
        pytest.param("Dir/a", "Dir", "dir", "dir/b", "dir/b", id="folder-renamed"),
    ],
)
def test_add_refuses_paths_that_differ_only_in_case(before, old, new, after, arg, tgit, scratch):
    """tgit rule (rulings 4 and 6.4): Windows can't hold both."""
    ok(tgit(scratch, "init"))
    make_files(scratch, {before: b"1"})
    ok(tgit(scratch, "add", "."))
    os.rename(scratch / old, scratch / new)
    make_files(scratch, {after: b"2"})
    assert_refused(tgit, scratch, "add", arg)


# --- the lock -----------------------------------------------------------------


def test_leftover_lock_stops_writers_but_not_ls_files(git, tgit, scratch, twin):
    run_steps([write("a"), add("a"), write("b")], git, tgit, scratch, twin)
    (scratch / ".tgit" / "index.lock").write_bytes(b"someone else's")
    (twin / ".git" / "index.lock").write_bytes(b"someone else's")
    before = snapshot(scratch)
    for args in (["add", "b"], ["write-tree"]):
        assert git(*args, cwd=twin, check=False).returncode == 128
        assert_fatal(tgit(scratch, *args))
        assert snapshot(scratch) == before
        assert (scratch / ".tgit" / "index.lock").read_bytes() == b"someone else's"
    assert ok(tgit(scratch, "ls-files")) == git("ls-files", cwd=twin)


def test_failed_rename_keeps_the_old_index_and_removes_the_lock(tgit, scratch, monkeypatch):
    """Assumes the lock file is renamed over the index with os.replace (or Path.replace)."""
    ok(tgit(scratch, "init"))
    make_files(scratch, {"a": b"a", "b": b"b"})
    ok(tgit(scratch, "add", "a"))

    for name in ("replace", "rename"):

        def fail_for_the_index(src, dst, *args, _real=getattr(os, name), **kwargs):
            if os.path.basename(dst) == "index":
                raise OSError("simulated crash")
            return _real(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, name, fail_for_the_index)
    assert_refused(tgit, scratch, "add", "b")


# --- fixes after verification -------------------------------------------------


def verbatim(path):
    r"""The `\\?\` form: Windows then keeps trailing dots and spaces, and long paths."""
    return "\\\\?\\" + str(path).replace("/", "\\")


@pytest.mark.skipif(sys.platform != "win32", reason=r"needs \\?\ paths")
@pytest.mark.parametrize("name", ["trail.", "sp ", "dd./f", ".git.", "sub/trail.", "sub/sp "])
def test_add_dot_never_silently_skips_a_name_windows_cannot_hold(name, tgit, scratch):
    ok(tgit(scratch, "init"))
    make_files(scratch, {"seed": b"s"})
    ok(tgit(scratch, "add", "seed"))
    make_files(scratch, {"good": b"g", "sub/good": b"g"})
    parts = name.split("/")
    paths = [verbatim(scratch / parts[0])]
    for part in parts[1:]:
        paths.append(f"{paths[-1]}\\{part}")
    try:
        for folder in paths[:-1]:
            if not os.path.isdir(folder):
                os.mkdir(folder)
        with open(paths[-1], "wb") as f:
            f.write(b"odd")
        assert_refused(tgit, scratch, "add", ".")
    finally:
        os.remove(paths[-1])
        for folder in reversed(paths[:-1]):
            if os.path.basename(folder) != "sub":
                os.rmdir(folder)


def test_add_of_a_thousand_nested_folders_adds_the_file_or_is_fatal(tgit, scratch):
    ok(tgit(scratch, "init"))
    folders = [verbatim(scratch) if sys.platform == "win32" else str(scratch)]
    try:
        for _ in range(1000):
            folder = os.path.join(folders[-1], "a")
            os.mkdir(folder)
            folders.append(folder)
        with open(os.path.join(folders[-1], "f"), "wb") as f:
            f.write(b"deep")
        code, out, err = tgit(scratch, "add", ".")
        assert b"Traceback" not in err
        if code == 0:
            assert ok(tgit(scratch, "ls-files")) == b"a/" * 1000 + b"f\n"
        else:
            assert_fatal((code, out, err))
            assert snapshot(scratch) is None
        assert not (scratch / ".tgit" / "index.lock").exists()
    finally:  # pytest's own clean-up can't remove a tree this deep
        if os.path.exists(os.path.join(folders[-1], "f")):
            os.remove(os.path.join(folders[-1], "f"))
        for folder in reversed(folders[1:]):
            os.rmdir(folder)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows blocks the rename")
def test_add_waits_for_a_program_that_briefly_holds_the_index(tgit, scratch):
    ok(tgit(scratch, "init"))
    make_files(scratch, {"a": b"a", "b": b"b"})
    ok(tgit(scratch, "add", "a"))
    held = open(scratch / ".tgit" / "index", "rb")
    stop = threading.Event()

    def let_go():  # 0.2 s after tgit has started writing
        while not stop.is_set() and not (scratch / ".tgit" / "index.lock").exists():
            time.sleep(0.001)
        stop.wait(0.2)
        held.close()

    thread = threading.Thread(target=let_go)
    thread.start()
    try:
        ok(tgit(scratch, "add", "b"))
    finally:
        stop.set()
        thread.join()
    assert ok(tgit(scratch, "ls-files")) == b"a\nb\n"


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows blocks the rename")
def test_add_gives_up_when_the_index_stays_held(tgit, scratch):
    ok(tgit(scratch, "init"))
    make_files(scratch, {"a": b"a", "b": b"b"})
    ok(tgit(scratch, "add", "a"))
    with open(scratch / ".tgit" / "index", "rb"):
        before = snapshot(scratch)
        code, out, err = tgit(scratch, "add", "b")
        assert_fatal((code, out, err))
        assert b"is in use by another program" in err
        assert snapshot(scratch) == before
        assert not (scratch / ".tgit" / "index.lock").exists()


def test_add_with_a_slash_after_a_file_that_became_a_folder(git, tgit, scratch, twin):
    steps = [write("d"), add("."), rm("d"), write("d/x"), add("d/")]
    run_steps(steps, git, tgit, scratch, twin)
    assert_same_index(git, tgit, scratch, twin)


@pytest.mark.parametrize("command", [["ls-files"], ["status"], ["diff"], ["diff", "--staged"]])
def test_an_index_that_is_being_replaced_is_read_again(command, tgit, scratch, monkeypatch):
    """While another process renames a new index into place, Windows refuses to open it."""
    (scratch / "a").write_bytes(b"1\n")
    ok(tgit(scratch, "init"))
    ok(tgit(scratch, "add", "a"))
    expected = ok(tgit(scratch, *command))
    real, blocked = io.open, []

    def briefly_blocked(file, *args, **kwargs):
        if not isinstance(file, int) and os.path.basename(file) == "index" and len(blocked) < 3:
            blocked.append(file)
            raise PermissionError(13, "Access is denied", str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", briefly_blocked)
    assert ok(tgit(scratch, *command)) == expected
    assert len(blocked) == 3


def test_without_a_time_of_birth_the_time_of_change_counts():
    """As on Linux, where Python doesn't give the first one."""
    from types import SimpleNamespace

    from tgit.index import new_entry

    times = SimpleNamespace(st_size=5, st_ctime_ns=11, st_mtime_ns=12)
    entry = new_entry(SimpleNamespace(stat=lambda: times), "a" * 40)
    assert (entry.size, entry.ctime_ns, entry.mtime_ns) == (5, 11, 12)
    times.st_birthtime_ns = 10
    assert new_entry(SimpleNamespace(stat=lambda: times), "a" * 40).ctime_ns == 10
