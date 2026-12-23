"""M2 piece 3: `status` and `status --porcelain`, checked against real Git.

A state is three snapshots: H (HEAD's commit), I (the index) and W (the folder). It is built
in `scratch` (.tgit, commits made with Git plumbing) and in a twin with a real .git.
Tests marked "tgit rule" are places where Git can't be the oracle.
"""

import _winapi
import itertools
import os
import shutil

import pytest

from conftest import PINNED
from tgit.cli import main

MTIMES = itertools.count(1_600_000_000)  # every write gets its own time: nothing is "racy"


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
        finally:
            monkeypatch.chdir(cwd.anchor)  # never keep a test folder in use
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


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    when = next(MTIMES)
    os.utime(path, (when, when))


def set_disk(root, files):
    for child in root.iterdir():
        if child.name in (".git", ".tgit"):
            continue
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    for name, data in files.items():
        put(root, name, data)


def snapshot(root):
    """Every file and folder with exact-case names (objects and reflogs aside)."""
    found = {}
    for folder, dirs, files in os.walk(root):
        rel = os.path.relpath(folder, root).replace("\\", "/")
        if rel in (".tgit", ".git"):
            dirs[:] = [d for d in dirs if d not in ("objects", "logs")]
        prefix = "" if rel == "." else rel + "/"
        for name in dirs:
            found[prefix + name + "/"] = None
        for name in files:
            with open(os.path.join(folder, name), "rb") as f:
                found[prefix + name] = f.read()
    return found


GIT_INIT = {}  # what `git init` makes, run once and then copied: processes are slow on Windows


def init_twin(git, twin):
    if not GIT_INIT:
        git("init", "-q", cwd=twin)
        for path in (twin / ".git").rglob("*"):
            GIT_INIT[path.relative_to(twin).as_posix()] = None if path.is_dir() else path.read_bytes()
        return
    (twin / ".git").mkdir()
    for name, data in sorted(GIT_INIT.items()):
        if data is None:
            (twin / name).mkdir(parents=True, exist_ok=True)
        else:
            (twin / name).write_bytes(data)


class Pair:
    def __init__(self, git, tgit, scratch, twin):
        self.git, self.tgit, self.scratch, self.twin = git, tgit, scratch, twin
        twin.mkdir()
        ok(tgit(scratch, "init"))
        init_twin(git, twin)
        self.roots = (scratch, twin)

    def commits(self, branches):
        """{branch: files} to {branch: hash}: parentless commits by one `git fast-import`,
        whose loose objects and refs are then copied into .tgit."""
        who = f"committer Ada <ada@example.com> {PINNED['GIT_COMMITTER_DATE']}\n".encode()
        stream = []
        for branch, files in branches.items():
            message = f"on {branch}\n".encode()
            stream.append(b"commit refs/heads/%s\n%s" % (branch.encode(), who))
            stream.append(b"data %d\n%sdeleteall\n" % (len(message), message))
            for path, data in files.items():
                stream.append(b"M 100644 inline %s\n" % path.encode())
                stream.append(b"data %d\n%s\n" % (len(data), data))
        args = ("-c", "fastimport.unpackLimit=100000", "fast-import", "--quiet", "--force")
        self.git(*args, cwd=self.twin, input=b"".join(stream))
        ours, theirs = self.scratch / ".tgit", self.twin / ".git"
        for source in (theirs / "objects").glob("??/*"):
            target = ours / "objects" / source.parent.name / source.name
            if not target.exists():
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(source.read_bytes())
        oids = {}
        for branch in branches:
            ref = (theirs / "refs" / "heads" / branch).read_bytes()
            (ours / "refs" / "heads" / branch).parent.mkdir(parents=True, exist_ok=True)
            (ours / "refs" / "heads" / branch).write_bytes(ref)
            oids[branch] = ref.strip().decode()
        return oids

    def commit(self, files, branch="main"):
        return self.commits({branch: files})[branch]

    def stage(self, index, work=None):
        """Make the index hold `index` and the folder hold `work` (default: the same)."""
        for root in self.roots:
            set_disk(root, index)
            repo = root / (".tgit" if root == self.scratch else ".git")
            (repo / "index").unlink(missing_ok=True)
            if root == self.scratch:
                ok(self.tgit(root, "add", "."))
            else:
                self.git("add", "-A", "-f", cwd=root)
            if work is not None:
                set_disk(root, work)

    def both(self, action):
        for root in self.roots:
            action(root)

    def git_status(self, cwd="."):
        args = ("status", "--porcelain", "--no-renames")
        return self.git(*args, cwd=self.twin / cwd)

    def assert_same_status(self, cwd="."):
        expected = self.git_status(cwd)
        before = snapshot(self.scratch)
        assert ok(self.tgit(self.scratch / cwd, "status", "--porcelain")) == expected
        assert snapshot(self.scratch) == before  # status writes nothing and leaves no lock
        return expected


@pytest.fixture
def pair(git, tgit, scratch, tmp_path):
    return Pair(git, tgit, scratch, tmp_path / "twin")


# --- --porcelain: byte for byte what Git prints -------------------------------

BASE = {"a": b"a\n", "b": b"b\n", "d/x": b"x\n", "d/e/y": b"y\n"}


def but(base=BASE, drop=(), **changes):
    """`base` without `drop`, plus changes; `__` in a keyword stands for `/`."""
    files = {k: v for k, v in base.items() if k not in drop}
    files.update({k.replace("__", "/"): v for k, v in changes.items()})
    return files


# name: (H or None for unborn, I, W or None for "as the index")
STATES = {
    "unborn-and-empty": (None, {}, None),
    "unborn-staged-and-untracked": (None, {"a": b"a\n"}, {"a": b"a\n", "n/m": b"m"}),
    "every-unstaged-and-staged-code": (
        {n: b"1\n" for n in ("sm", "um", "mm", "md", "ud", "sd", "sdk")},
        {
            "sm": b"2\n",
            "um": b"1\n",
            "mm": b"2\n",
            "md": b"2\n",
            "ud": b"1\n",
            "sa": b"new\n",
            "am": b"new\n",
            "ad": b"new\n",
        },
        {
            "sm": b"2\n",
            "um": b"2\n",
            "mm": b"3\n",
            "sa": b"new\n",
            "am": b"newer\n",
            "sdk": b"1\n",  # staged delete, file kept: "D " and "??"
        },
    ),
    "empty-binary-and-crlf": (
        {"e": b"", "bin": bytes(range(256)), "dos": b"a\r\n"},
        {"e": b"", "bin": bytes(range(256)), "dos": b"a\r\n"},
        {"e": b"x", "bin": bytes(range(255, -1, -1)), "dos": b"a\n"},
    ),
    "untracked-folders-collapse": (
        BASE,
        BASE,
        but(u__v__w=b"1", u__z=b"2", d__e__new__f=b"3", d__g=b"4"),
    ),
    "cached-removal-collapses-the-folder": (BASE, but(drop=("d/x", "d/e/y")), BASE),
    "file-replaced-by-a-folder": (BASE, BASE, but(drop=("a",), a__in=b"i")),
    "folder-replaced-by-a-file": (BASE, BASE, but(drop=("d/x", "d/e/y"), d=b"file")),
    "sort-order-tracked-first": (
        {"foo.txt": b"1", "foo/x": b"1", "foo-bar": b"1", "Z": b"1"},
        {"foo.txt": b"2", "foo/x": b"2", "foo-bar": b"2", "Z": b"2"},
        {"foo/x": b"3", "0": b"u", "foo0": b"u", "fop/q": b"u", "fop.c": b"u"},
    ),
    "quoting-spaces-and-non-ascii": (
        {"a b": b"1", "é.txt": b"1", "s p/q": b"1"},
        {"a b": b"2", "é.txt": b"1", "s p/q": b"1", "日本": b"n"},
        {"a b": b"3", "s p/q": b"1", "é/f": b"u", "new dir/f": b"u", "c d": b"u"},
    ),
}


@pytest.mark.parametrize("state", STATES.values(), ids=STATES.keys())
def test_porcelain_matches_git(state, pair):
    head, index, work = state
    if head is not None:
        pair.commit(head)
    pair.stage(index, work)
    pair.assert_same_status()


def test_porcelain_from_a_subfolder_is_root_relative(pair):
    pair.commit(BASE)
    pair.stage(BASE, but(a=b"changed", d__e__y=b"changed", d__e__new=b"n", top=b"t"))
    pair.assert_same_status(cwd="d/e")


def test_nested_repositories_show_as_folders_and_empty_folders_not_at_all(pair, git):
    pair.commit(BASE)
    pair.stage(BASE)

    def nest(root):
        (root / "n").mkdir()
        git("init", "-q", "r", cwd=root / "n")
        put(root, "n/r/inside", b"i")
        git("init", "-q", "solo", cwd=root)
        put(root, "solo/inside", b"i")
        (root / "hollow" / "deeper").mkdir(parents=True)

    pair.both(nest)
    assert pair.assert_same_status() == b"?? n/\n?? solo/\n"


def test_a_case_only_rename_is_not_reported(pair):
    pair.commit(BASE)
    pair.stage(BASE)
    pair.both(lambda root: os.rename(root / "a", root / "A"))
    pair.both(lambda root: os.rename(root / "d", root / "D"))
    assert pair.assert_same_status() == b""


def test_tgit_rule_a_same_size_edit_with_the_old_time_restored_is_modified(pair):
    pair.commit({"a": b"one\n"})
    pair.stage({"a": b"one\n"})
    path = pair.scratch / "a"
    before = path.stat()
    path.write_bytes(b"two\n")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert ok(pair.tgit(pair.scratch, "status", "--porcelain")) == b" M a\n"


# --- the short human summary (tgit's own text) --------------------------------

NOTHING = b"nothing to commit: no changes are staged\n"


def assert_text(pair, expected, cwd="."):
    before = snapshot(pair.scratch)
    assert ok(pair.tgit(pair.scratch / cwd, "status")) == expected
    assert snapshot(pair.scratch) == before


def test_status_text_unborn_and_empty(pair):
    assert_text(pair, b"On branch main\nNo commits yet\n" + NOTHING)


def test_status_text_with_every_section_from_a_subfolder(pair):
    pair.commit(BASE)
    pair.stage(
        but(a=b"staged", new=b"n", drop=("b",)),
        but(a=b"staged", new=b"n", d__x=b"edited", notes__n=b"u", drop=("b",)),
    )
    expected = (
        b"On branch main\n"
        b"Staged:\n  M  a\n  D  b\n  A  new\n"
        b"Not staged:\n  M  d/x\n"
        b"Untracked:\n  notes/\n"
    )
    assert_text(pair, expected, cwd="d")


def test_status_text_with_nothing_staged_says_so_last(pair):
    pair.commit(BASE)
    pair.stage(BASE, but(drop=("a",), z=b"u"))
    expected = b"On branch main\nNot staged:\n  D  a\nUntracked:\n  z\n" + NOTHING
    assert_text(pair, expected)


def test_status_text_detached_names_the_short_hash(pair, git):
    oid = pair.commit(BASE)
    pair.stage(BASE)
    (pair.scratch / ".tgit" / "HEAD").write_bytes(oid.encode() + b"\n")
    short = git("rev-parse", "--short", oid, cwd=pair.twin).strip()
    assert_text(pair, b"HEAD detached at " + short + b"\n" + NOTHING)


# --- failures ------------------------------------------------------------------


def junction_to_outside(pair, tmp_path, name):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x").write_bytes(b"precious\n")
    _winapi.CreateJunction(str(outside), str(pair.scratch / name))
    return outside


@pytest.mark.parametrize("name", ["link", "d"], ids=["untracked", "where-a-folder-was"])
def test_tgit_rule_a_junction_is_fatal(name, pair, tmp_path):
    pair.commit(BASE)
    pair.stage(BASE)
    if name == "d":
        shutil.rmtree(pair.scratch / "d")
    outside = junction_to_outside(pair, tmp_path, name)
    try:
        for args in (("status",), ("status", "--porcelain")):
            assert_fatal(pair.tgit(pair.scratch, *args))
        assert snapshot(outside) == {"x": b"precious\n"}
    finally:
        if (pair.scratch / name).is_junction():
            os.rmdir(pair.scratch / name)  # removes the junction, never what it points to


@pytest.mark.parametrize("damage", ["index", "packed-refs"])
def test_status_of_a_damaged_repository_is_fatal(damage, pair):
    pair.commit(BASE)
    pair.stage(BASE)
    repo = pair.scratch / ".tgit"
    if damage == "index":
        (repo / "index").write_bytes((repo / "index").read_bytes()[:-1] + b"?")
    else:
        (repo / "packed-refs").write_bytes(b"# pack-refs with: peeled\n")
    before = snapshot(pair.scratch)
    assert_fatal(pair.tgit(pair.scratch, "status", "--porcelain"))
    assert snapshot(pair.scratch) == before


@pytest.mark.parametrize("args", [("status", "--porcelain"), ("switch", "other")], ids=" ".join)
def test_tgit_rule_two_disk_names_that_fold_to_one_are_fatal(args, pair):
    pair.commits({"main": {"k": b"k\n"}, "other": {"k": b"2\n"}})
    pair.stage({"k": b"k\n"})
    put(pair.scratch, "\u212a", b"the Kelvin sign\n")
    assert len(os.listdir(pair.scratch)) == 3  # NTFS keeps both
    before = snapshot(pair.scratch)
    result = pair.tgit(pair.scratch, *args)
    assert_fatal(result)
    assert b"lose work" not in result[2], result[2]  # the folder itself is refused
    assert snapshot(pair.scratch) == before


def test_status_outside_a_repository_is_fatal(tgit, scratch):
    assert_fatal(tgit(scratch, "status"))
