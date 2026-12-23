"""M2 piece 2: refs, HEAD, `update-ref`, `branch` and naming a commit.

History is built with real Git plumbing, and ref files are written by hand (no reflog), so
these tests need neither `tgit add` nor `tgit commit`. Real Git is the oracle where it can
be; tests marked "tgit rule" are places where tgit is stricter than Git.
"""

import builtins
import hashlib
import io
import os
import shutil

import pytest

from conftest import PINNED, run_git
from tgit import refs
from tgit.cli import main
from tgit.repo import init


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


def ours(git, scratch, *args, **kwargs):
    """Real Git working on tgit's repo."""
    return git(
        "--no-optional-locks",
        "--git-dir=.tgit",
        f"--work-tree={scratch}",
        *args,
        cwd=scratch,
        **kwargs,
    )


def text(data):
    return data.decode().strip()


class Repo:
    """A .tgit filled by real Git: two commits on main, `other` on the first one."""

    def __init__(self, git, scratch):
        self.git, self.root, self.dir = git, scratch, scratch / ".tgit"

    def build(self):
        git, scratch = self.git, self.root
        self.blob = text(ours(git, scratch, "hash-object", "-w", "--stdin", input=b"hi\n"))
        entry = f"100644 blob {self.blob}\ta\n".encode()
        self.tree = text(ours(git, scratch, "mktree", input=entry))
        self.first = self.commit("first")
        self.second = self.commit("second", self.first)
        self.ref("main", self.second)
        self.ref("other", self.first)
        assert not (self.dir / "logs").exists()  # a reflog would change what Git prints

    def commit(self, message, *parents):
        args = [arg for parent in parents for arg in ("-p", parent)]
        return text(ours(self.git, self.root, "commit-tree", self.tree, *args, "-m", message))

    def ref(self, name, oid):
        path = self.dir / "refs" / "heads" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(oid.encode() + b"\n")

    def head(self, value):
        data = value if len(value) == 40 else f"ref: refs/heads/{value}"
        (self.dir / "HEAD").write_bytes(data.encode() + b"\n")

    def read(self, name):
        return (self.dir / name).read_bytes()

    def state(self):
        """HEAD, the index and every ref or lock file: what a refusal must not change."""
        found = [self.dir / "HEAD", *self.dir.glob("*.lock"), *self.dir.glob("index")]
        found += self.dir.glob("packed-refs")
        found += [p for p in (self.dir / "refs").rglob("*") if p.is_file()]
        return {p.relative_to(self.dir).as_posix(): p.read_bytes() for p in found}


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = tmp_path_factory.mktemp("template")
    init(root)
    built = Repo(run_git, root)
    built.build()
    return built


@pytest.fixture
def repo(template, git, scratch):
    shutil.copytree(template.dir, scratch / ".tgit")
    built = Repo(git, scratch)
    for field in ("blob", "tree", "first", "second"):
        setattr(built, field, getattr(template, field))
    return built


def assert_refused(tgit, repo, *args):
    """Exit 128, a `fatal:` line, nothing on stdout, and no ref, lock or index changed."""
    before = repo.state()
    code, out, err = tgit(repo.root, *args)
    assert code == 128, err
    assert out == b""
    assert err.startswith((b"fatal: ", b"error: ")) and b"fatal: " in err, err
    assert b"Traceback" not in err
    assert repo.state() == before


# --- branch: listing ----------------------------------------------------------


def nested(repo):
    for name in ("Zeta", "feature/a", "feature/b", "a-b", "a0", "é"):
        repo.ref(name, repo.first)


def detached(repo):
    repo.head(repo.first)


def unborn_with_branches(repo):
    repo.head("nothing-yet")


def unborn_and_empty(repo):
    (repo.dir / "refs" / "heads" / "main").unlink()
    (repo.dir / "refs" / "heads" / "other").unlink()


def stray_lock(repo):
    repo.ref("main.lock", repo.first)


@pytest.mark.parametrize(
    "setup", [nested, detached, unborn_with_branches, unborn_and_empty, stray_lock]
)
def test_branch_lists_like_git(setup, repo, git, tgit):
    setup(repo)
    expected = ours(git, repo.root, "branch")
    assert ok(tgit(repo.root, "branch")) == expected


# --- branch: creating, and naming the start commit ----------------------------

STARTS = {
    "default": lambda r: None,
    "nested-branch": lambda r: "topic/x",
    "full-hash": lambda r: r.first,
    "4-digits": lambda r: r.first[:4],
    "7-digits-uppercase": lambda r: r.first[:7].upper(),
}


@pytest.mark.parametrize("start", STARTS.values(), ids=STARTS.keys())
def test_branch_creates_a_ref_at_the_commit_git_resolves(start, repo, git, tgit):
    repo.ref("topic/x", repo.first)
    rev = start(repo)
    expected = ours(git, repo.root, "rev-parse", "--verify", f"{rev or 'HEAD'}^{{commit}}")
    head = repo.read("HEAD")
    assert ok(tgit(repo.root, "branch", "new/one", *([rev] if rev else []))) == b""
    assert repo.read("refs/heads/new/one") == expected
    assert repo.read("HEAD") == head
    assert not (repo.dir / "refs" / "heads" / "new" / "one.lock").exists()


def test_branch_from_a_detached_head_starts_there(repo, tgit):
    repo.head(repo.first)
    ok(tgit(repo.root, "branch", "new"))
    assert repo.read("refs/heads/new") == repo.first.encode() + b"\n"


def test_branch_takes_over_an_empty_leftover_folder(repo, tgit):
    (repo.dir / "refs" / "heads" / "feature").mkdir()
    ok(tgit(repo.root, "branch", "feature"))
    assert repo.read("refs/heads/feature") == repo.second.encode() + b"\n"


@pytest.mark.parametrize(
    "name", ["a..b", "a b", "x.lock", "HEAD"]
)
def test_branch_refuses_names_git_refuses(name, repo, git, tgit):
    assert ours(git, repo.root, "check-ref-format", "--branch", name, check=False).returncode != 0
    assert_refused(tgit, repo, "branch", name)


def test_branch_refuses_a_name_starting_with_a_dash(repo, git, tgit):
    assert ours(git, repo.root, "branch", "--", "-x", check=False).returncode == 128
    assert_refused(tgit, repo, "branch", "--", "-x")


@pytest.mark.parametrize(
    "name", ["@", "heads/main", "con", "x/NUL.txt", "a|b", "a1" * 20]
)
def test_branch_refuses_names_that_would_mislead_or_not_fit_on_windows(name, repo, tgit):
    """tgit rule."""
    assert_refused(tgit, repo, "branch", name)


@pytest.mark.parametrize(
    "existing, new",
    [("main", "main"), ("feature", "feature/a"), ("feature/a", "feature")],
    ids=["same-name", "file-then-folder", "folder-then-file"],
)
def test_branch_refuses_a_taken_name_like_git(existing, new, repo, git, tgit):
    repo.ref(existing, repo.first)
    assert ours(git, repo.root, "branch", new, check=False).returncode == 128
    assert_refused(tgit, repo, "branch", new)


@pytest.mark.parametrize(
    "existing, new",
    [("main", "MAIN"), ("Feature/a", "feature/b")],
    ids=["branch", "folder"],
)
def test_branch_refuses_a_name_differing_only_in_case(existing, new, repo, tgit):
    """tgit rule."""
    repo.ref(existing, repo.first)
    assert_refused(tgit, repo, "branch", new)


def test_branch_cannot_give_the_unborn_branch_a_history_through_case(repo, tgit):
    """tgit rule: on Windows refs/heads/DEV is also the unborn `dev`."""
    repo.head("dev")
    assert_refused(tgit, repo, "branch", "DEV", "main")


BAD_STARTS = {
    "unknown": lambda r: "nope",
    "wrong-case": lambda r: "Other",  # tgit rule: Git on Windows finds `other`
    "3-digits": lambda r: r.first[:3],
    "blob": lambda r: r.blob[:8],
}


@pytest.mark.parametrize("start", BAD_STARTS.values(), ids=BAD_STARTS.keys())
def test_branch_refuses_a_start_that_is_not_a_commit(start, repo, tgit):
    assert_refused(tgit, repo, "branch", "new", start(repo))


def test_branch_in_an_unborn_repo_is_fatal(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    assert ours(git, scratch, "branch", "x", check=False).returncode == 128
    code, out, err = tgit(scratch, "branch", "x")
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: ")
    assert not (scratch / ".tgit" / "refs" / "heads" / "x").exists()


def twins_by_prefix(make_content, kind, digits=4):
    """Two different contents whose object names start with the same `digits` digits."""
    seen = {}
    number = 0
    while True:
        data = make_content(number)
        oid = hashlib.sha1(b"%s %d\0%s" % (kind, len(data), data)).hexdigest()
        if oid[:digits] in seen:
            return seen[oid[:digits]], (data, oid)
        seen[oid[:digits]] = (data, oid)
        number += 1


def store(git, repo, kind, data):
    args = ("hash-object", "-t", kind, "-w", "--stdin")
    return text(ours(git, repo.root, *args, input=data))


def commit_bytes(repo, message):
    who = "Ada <ada@example.com> 1700000000 +0000"
    return f"tree {repo.tree}\nauthor {who}\ncommitter {who}\n\n{message}\n".encode()


def test_a_short_hash_matching_two_commits_is_ambiguous(repo, git, tgit):
    (one, one_oid), (two, two_oid) = twins_by_prefix(
        lambda n: commit_bytes(repo, f"c{n}"), b"commit"
    )
    assert store(git, repo, "commit", one) == one_oid
    assert store(git, repo, "commit", two) == two_oid
    probe = ours(git, repo.root, "rev-parse", "--verify", one_oid[:4], check=False)
    assert probe.returncode != 0
    assert_refused(tgit, repo, "branch", "new", one_oid[:4])


def test_a_short_hash_also_matching_a_blob_is_ambiguous(repo, git, tgit):
    """tgit rule (Git's `log` would pick the commit)."""
    prefix = repo.first[:4]
    number = 0
    while True:
        data = b"%d\n" % number
        if hashlib.sha1(b"blob %d\0%s" % (len(data), data)).hexdigest()[:4] == prefix:
            break
        number += 1
    store(git, repo, "blob", data)
    assert_refused(tgit, repo, "branch", "new", prefix)


def test_a_name_that_is_both_a_branch_and_a_short_hash_is_ambiguous(repo, tgit):
    """tgit rule (Git picks the branch and only warns)."""
    repo.ref(repo.first[:4], repo.second)
    assert_refused(tgit, repo, "branch", "new", repo.first[:4])


# --- update-ref ---------------------------------------------------------------


@pytest.mark.parametrize(
    "head, ref, written",
    [
        ("main", "refs/heads/new/x", "refs/heads/new/x"),
        ("main", "HEAD", "refs/heads/main"),
        ("unborn", "HEAD", "refs/heads/unborn"),
        ("detached", "HEAD", "HEAD"),
    ],
    ids=["new-branch", "HEAD-moves-the-branch", "HEAD-unborn", "HEAD-detached"],
)
def test_update_ref_writes_what_git_writes(head, ref, written, repo, git, tgit):
    repo.head(repo.first if head == "detached" else head)
    target = repo.commit("third", repo.second)
    assert ok(tgit(repo.root, "update-ref", ref, target)) == b""
    assert repo.read(written) == target.encode() + b"\n"
    if written != "HEAD":
        expected_head = repo.first if head == "detached" else f"ref: refs/heads/{head}"
        assert repo.read("HEAD") == expected_head.encode() + b"\n"
    assert text(ours(git, repo.root, "rev-parse", ref)) == target
    assert not list(repo.dir.rglob("*.lock"))


BAD_UPDATES = {
    "missing-object": lambda r: ("refs/heads/main", "1" * 40),
    "blob-through-HEAD": lambda r: ("HEAD", r.blob),
    "bare-name": lambda r: ("main", r.first),
    "escaping-name": lambda r: ("refs/heads/../../x", r.first),
    "all-zeros": lambda r: ("refs/heads/main", "0" * 40),
    "case-clash": lambda r: ("refs/heads/Main", r.first),
}


@pytest.mark.parametrize("args", BAD_UPDATES.values(), ids=BAD_UPDATES.keys())
def test_update_ref_refuses(args, repo, tgit):
    assert_refused(tgit, repo, "update-ref", *args(repo))
    assert not (repo.dir / "main").exists()


# --- locks, failed writes and repos tgit does not handle ----------------------


@pytest.mark.parametrize(
    "lock, args",
    [
        ("refs/heads/new.lock", ("branch", "new")),
        ("refs/heads/main.lock", ("update-ref", "refs/heads/main", "FIRST")),
        ("HEAD.lock", ("update-ref", "HEAD", "FIRST")),
    ],
    ids=["branch", "update-ref-branch", "update-ref-HEAD"],
)
def test_a_stale_lock_is_fatal_and_survives(lock, args, repo, tgit):
    if lock == "HEAD.lock":
        repo.head(repo.second)  # detached, so HEAD itself is what would be written
    (repo.dir / lock).write_bytes(b"someone else")
    assert_refused(tgit, repo, *[repo.first if a == "FIRST" else a for a in args])
    assert repo.read(lock) == b"someone else"


def test_update_ref_that_cannot_rename_leaves_the_ref_and_no_lock(repo, tgit, monkeypatch):
    real = os.replace

    def fail_on_main(source, target, *args, **kwargs):
        if os.path.basename(target) == "main":
            raise PermissionError("in use")
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_on_main)
    assert_refused(tgit, repo, "update-ref", "refs/heads/main", repo.first)


def test_packed_refs_are_fatal(repo, tgit):
    """tgit rule."""
    (repo.dir / "packed-refs").write_bytes(f"{repo.first} refs/heads/packed\n".encode())
    assert_refused(tgit, repo, "branch")


def test_a_garbage_branch_file_is_fatal(repo, tgit):
    """tgit rule."""
    (repo.dir / "refs" / "heads" / "broken").write_bytes(b"garbage\n")
    assert_refused(tgit, repo, "branch")


# --- fixes after verification -------------------------------------------------


def block_reads(monkeypatch, name, times):
    """Make the first `times` opens for reading of the file `name` raise, as Windows does
    while another process replaces it. Returns the list of blocked attempts."""
    blocked = []
    real = io.open

    def fake(file, mode="r", *args, **kwargs):
        reading = not set(mode) & set("wxa+")
        if reading and not isinstance(file, int) and os.path.basename(file) == name:
            if len(blocked) < times:
                blocked.append(file)
                raise PermissionError(13, "Access is denied", str(file))
        return real(file, mode, *args, **kwargs)

    monkeypatch.setattr(io, "open", fake)
    monkeypatch.setattr(builtins, "open", fake)
    return blocked


@pytest.mark.parametrize("name", ["HEAD", "main"])
def test_a_ref_that_is_briefly_unreadable_is_read_again(name, repo, git, tgit, monkeypatch):
    expected = ours(git, repo.root, "log")
    blocked = block_reads(monkeypatch, name, 3)
    assert ok(tgit(repo.root, "log")) == expected
    assert len(blocked) == 3


@pytest.mark.parametrize("name", ["HEAD", "main"])
def test_a_ref_that_stays_unreadable_is_fatal_after_retrying(name, repo, tgit, monkeypatch):
    blocked = block_reads(monkeypatch, name, 10**9)
    code, out, err = tgit(repo.root, "log")
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: ") and b"Traceback" not in err
    assert len(blocked) > 1


def test_branch_refuses_a_name_that_is_not_valid_unicode(repo, tgit):
    before = sorted((repo.dir / "refs").rglob("*"))
    assert_refused(tgit, repo, "branch", "a\udcff")
    assert sorted((repo.dir / "refs").rglob("*")) == before


# --- beside another process ---------------------------------------------------


@pytest.mark.parametrize("gone", ["file", "folder"])
def test_a_branch_deleted_during_the_listing_is_left_out(gone, repo, tgit, monkeypatch):
    repo.ref("feat/x", repo.first)
    folder = repo.dir / "refs" / "heads" / "feat"
    real_scandir, real_read = os.scandir, refs.read_file

    def scandir(path):
        if gone == "folder" and os.path.basename(path) == "feat" and folder.exists():
            (folder / "x").unlink()
            folder.rmdir()
        return real_scandir(path)

    def read_file(path):
        if gone == "file" and path.name == "x" and path.exists():
            path.unlink()
        return real_read(path)

    monkeypatch.setattr(refs, "read_file", read_file)
    monkeypatch.setattr(os, "scandir", scandir)
    assert ok(tgit(repo.root, "branch")) == b"* main\n  other\n"


def test_a_missing_refs_folder_is_fatal(repo, tgit):
    shutil.rmtree(repo.dir / "refs" / "heads")
    code, out, err = tgit(repo.root, "branch")
    assert (code, out) == (128, b"") and err.startswith(b"fatal: "), err


def block_lock(monkeypatch, times):
    """Creating a lock fails `times` times, as Windows does while an old one is going away."""
    blocked = []
    real = io.open

    def fake(file, mode="r", *args, **kwargs):
        if "x" in mode and str(file).endswith(".lock") and len(blocked) < times:
            blocked.append(file)
            raise PermissionError(13, "Permission denied", str(file))
        return real(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake)
    return blocked


def test_a_lock_that_is_just_being_deleted_is_tried_again(repo, tgit, monkeypatch):
    blocked = block_lock(monkeypatch, 3)
    ok(tgit(repo.root, "branch", "new"))
    assert len(blocked) == 3


def test_a_lock_that_can_never_be_made_is_fatal(repo, tgit, monkeypatch):
    blocked = block_lock(monkeypatch, 10**9)
    code, _, err = tgit(repo.root, "branch", "new")
    assert code == 128 and b"in use by another program" in err, err
    assert len(blocked) > 1
