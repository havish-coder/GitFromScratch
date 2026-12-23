"""M4 piece 4: conflicts in the index (stages 1, 2, 3), checked against real Git.

`tgit merge` doesn't exist yet, so real Git makes the state, once per run: a conflicted merge,
plus `update-index --index-info` for what a merge can't give. Each test copies that repository
twice: a twin with .git, and `scratch` where the same folder is called .tgit.
"""

import hashlib
import re
import shutil

import pytest

import tgit.index as tindex
from conftest import PINNED, run_git
from test_index import (  # noqa: F401  (pinned_env and tgit are fixtures)
    assert_fatal,
    build_index,
    entry,
    ok,
    ours,
    pinned_env,
    stored,
    tgit,
)
from tgit.repo import TgitError


def blob_name(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def text(middle):
    """Enough unique lines that changes to the first and last one merge cleanly."""
    return b"one\ntwo\nthree\n" + middle + b"five\nsix\nseven\n"


BOTH = (text(b"base\n"), text(b"ours\n"), text(b"theirs\n"))
UU = ["both", "d/in", "sp ace", "n\u00e4"]

BASE = {
    "a0": b"before\n",
    **{name: BOTH[0] for name in UU},
    "auto": text(b"four\n"),
    "bin": b"\0base",
    "dm": b"base dm\n",
    "d/md": b"base md\n",
    "gone": b"will be unstaged\n",
    "theirs": b"old\n",
    "zz": b"last\n",
}
OURS = {
    **BASE,
    **{name: BOTH[1] for name in UU},
    "aa": b"ours added\n",
    "auto": b"ONE\n" + text(b"four\n")[4:],
    "bin": b"\0ours",
    "dm": b"ours dm\n",
}
del OURS["d/md"]
SIDE = {
    **BASE,
    **{name: BOTH[2] for name in UU},
    "aa": b"theirs added\n",
    "auto": text(b"four\n")[:-6] + b"SEVEN\n",
    "bin": b"\0theirs",
    "d/md": b"theirs md\n",
    "theirs": b"new from side\n",
}
del SIDE["dm"]

# path -> the stages it has after the merge and the index-info below
STAGES = {
    **{name: (1, 2, 3) for name in (*UU, "bin")},
    "aa": (2, 3),
    "dm": (1, 2),
    "d/md": (1, 3),
    "x-dd": (1,),
    "x-au": (2,),
    "x-ua": (3,),
}
CONFLICTED = sorted(STAGES, key=str.encode)


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def remove(root, name):
    path = root / name
    shutil.rmtree(path) if path.is_dir() else path.unlink()


@pytest.fixture(scope="module")
def merged(tmp_path_factory):
    """The template: a Git repository stopped in a conflicted merge of `side` into `main`."""
    root = tmp_path_factory.mktemp("merged")
    run_git("init", "-q", cwd=root)
    who = f"committer Ada <ada@example.com> {PINNED['GIT_COMMITTER_DATE']}\n".encode()
    stream = []
    for mark, (branch, files, parent) in enumerate(
        [("main", BASE, None), ("side", SIDE, 1), ("main", OURS, 1)], start=1
    ):
        stream.append(b"commit refs/heads/%s\nmark :%d\n%s" % (branch.encode(), mark, who))
        stream.append(b"data 2\nc\n")
        if parent:
            stream.append(b"from :%d\n" % parent)
        stream.append(b"deleteall\n")
        for path, data in files.items():
            stream.append(b'M 100644 inline "%s"\n' % path.encode())
            stream.append(b"data %d\n%s\n" % (len(data), data))
    run_git(
        "-c", "fastimport.unpackLimit=1000", "fast-import", "--quiet",
        cwd=root, input=b"".join(stream),
    )
    run_git("checkout", "-q", "-f", "main", cwd=root)
    result = run_git(
        "-c", "merge.conflictStyle=merge", "merge", "-X", "no-renames",
        "-X", "diff-algorithm=myers", "side", cwd=root, check=False,
    )
    assert result.returncode == 1, result.stderr

    # DD, AU, UA, a staged new file and a staged removal, in one call.
    oid = blob_name(BOTH[0])
    info = [f"100644 {oid} {STAGES[p][0]}\t{p}" for p in ("x-dd", "x-au", "x-ua")]
    info += [f"100644 {oid} 0\tstaged-new", f"0 {'0' * 40} 0\tgone"]
    run_git("update-index", "--index-info", cwd=root, input=("\n".join(info) + "\n").encode())
    put(root, "staged-new", BOTH[0])
    put(root, "x-au", b"au on disk\n")
    put(root, "a0", b"before, then edited\n")  # unstaged, ahead of every conflict
    put(root, "zz", b"last, then edited\n")  # unstaged, after every conflict
    put(root, "d/untracked", b"u\n")
    put(root, "new-folder/u", b"u\n")
    return root


class Repos:
    def __init__(self, git, tgit, scratch, twin):
        self.git, self.tgit, self.scratch, self.twin = git, tgit, scratch, twin
        self.roots = (scratch, twin)

    def expected(self, *args, cwd="."):
        return self.git("--no-optional-locks", *args, cwd=self.twin / cwd)

    def stages(self):
        """Git's `ls-files -s` of the twin."""
        return self.expected("ls-files", "-s")

    def assert_prints(self, expected, *args, cwd="."):
        before = (self.scratch / ".tgit" / "index").read_bytes()
        assert ok(self.tgit(self.scratch / cwd, *args)) == expected
        assert (self.scratch / ".tgit" / "index").read_bytes() == before

    def state(self):
        """What a refused command must leave alone."""
        repo = self.scratch / ".tgit"
        names = ("index", "HEAD", "refs/heads/main", "MERGE_HEAD", "MERGE_MSG")
        return [(repo / name).read_bytes() for name in names], stored(self.scratch)


@pytest.fixture
def repos(merged, git, tgit, scratch, tmp_path):
    twin = tmp_path / "twin"
    shutil.copytree(merged, twin)
    shutil.copytree(merged, scratch, dirs_exist_ok=True)
    (scratch / ".git").rename(scratch / ".tgit")
    # Lets real Git read scratch without listing .tgit as untracked.
    put(scratch, ".tgit/info/exclude", b"/.tgit/\n")
    return Repos(git, tgit, scratch, twin)


def parse_stages(listing):
    """(entries, conflicts) as {path: hash} and {path: (base, ours, theirs)}, from
    `git ls-files -s -z`."""
    entries, conflicts = {}, {}
    for line in listing.split(b"\0")[:-1]:
        fields, path = line.split(b"\t", 1)
        _, oid, stage = fields.split()
        if stage == b"0":
            entries[path] = oid.decode()
        else:
            conflicts.setdefault(path, [None] * 3)[int(stage) - 1] = oid.decode()
    return entries, {path: tuple(three) for path, three in conflicts.items()}


def names_and_hashes(result):
    entries, conflicts = result
    return {path: e.oid for path, e in entries.items()}, dict(conflicts)


def write_index(scratch, data):
    (scratch / ".tgit" / "index").write_bytes(data)


def test_the_state_under_test_has_the_stages_we_think(repos):
    """Guards the fixture, not tgit: this one passes from the start."""
    conflicts = parse_stages(repos.expected("ls-files", "-s", "-z"))[1]
    found = {
        path.decode(): tuple(n for n, oid in enumerate(three, 1) if oid)
        for path, three in conflicts.items()
    }
    assert found == STAGES


# --- read_stages, read_index, index_bytes --------------------------------------


def test_read_stages_reads_the_index_git_wrote(repos):
    expected = parse_stages(repos.expected("ls-files", "-s", "-z"))
    assert names_and_hashes(tindex.read_stages(repos.scratch / ".tgit")) == expected


def test_read_index_refuses_conflicts_and_names_every_path(repos):
    with pytest.raises(TgitError) as error:
        tindex.read_index(repos.scratch / ".tgit")
    message = str(error.value)
    assert [p for p in ("aa", "both", "d/in", "d/md", "x-ua") if p not in message] == []
    assert "tgit add" in message


def test_git_reads_what_index_bytes_writes_back(repos):
    entries, conflicts = tindex.read_stages(repos.scratch / ".tgit")
    write_index(repos.scratch, tindex.index_bytes(entries, conflicts))
    assert ours(repos.git, repos.scratch, "ls-files", "-s") == repos.stages()
    status = ("status", "--porcelain")
    assert ours(repos.git, repos.scratch, *status) == repos.expected(*status)


SEVEN = {  # combination -> the code `git status` gives it
    (1,): b"DD",
    (2,): b"AU",
    (3,): b"UA",
    (1, 2): b"UD",
    (1, 3): b"DU",
    (2, 3): b"AA",
    (1, 2, 3): b"UU",
}


def test_all_seven_stage_combinations_round_trip_and_git_reads_them(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    oids = [
        git("--git-dir=.tgit", "hash-object", "-w", "--stdin", input=data, cwd=scratch)
        .decode()
        .strip()
        for data in BOTH
    ]
    # Conflicts and normal entries interleave, and are given out of order.
    names = {stages: b"c%d" % n for n, stages in enumerate(SEVEN)}
    conflicts = {
        names[stages]: tuple(oids[n - 1] if n in stages else None for n in (1, 2, 3))
        for stages in reversed(list(SEVEN))
    }
    entries = {
        name: tindex.Entry(oids[0], 0, 0, 0) for name in (b"d", b"c3.x", b"c1-x", b"b")
    }
    write_index(scratch, tindex.index_bytes(entries, conflicts))

    rows = [(path, 0, oids[0]) for path in entries]
    rows += [(names[stages], n, oids[n - 1]) for stages in SEVEN for n in stages]
    expected = b"".join(
        b"100644 %s %d\t%s\n" % (oid.encode(), stage, path) for path, stage, oid in sorted(rows)
    )
    assert ours(git, scratch, "ls-files", "-s") == expected
    status = ours(git, scratch, "status", "--porcelain", "-uno").splitlines()
    codes = {line[3:]: line[:2] for line in status if line[3:] not in entries}
    assert codes == {names[stages]: code for stages, code in SEVEN.items()}
    assert names_and_hashes(tindex.read_stages(scratch / ".tgit")) == (
        {path: e.oid for path, e in entries.items()},
        conflicts,
    )


def test_a_conflicted_path_longer_than_4095_bytes_round_trips(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    oid = blob_name(b"")
    long_name = b"/".join([b"d" * 99] * 50)
    conflicts = {long_name: (None, oid, oid), b"e": (oid, None, None)}
    write_index(scratch, tindex.index_bytes({}, conflicts))
    listed = ours(git, scratch, "ls-files", "-s", "-z")
    assert parse_stages(listed) == ({}, conflicts)
    assert names_and_hashes(tindex.read_stages(scratch / ".tgit")) == ({}, conflicts)


OID = "ce013625030ba8dba906f756967f9e9ca394464a"


def staged(path, stage=0, flags=0):
    return entry(path, OID, stage=stage, flags=flags)


DAMAGED = {
    "stage-0-before-stages": ([staged(b"a"), staged(b"a", 2)], "damaged"),
    "stages-out-of-order": ([staged(b"a", 3), staged(b"a", 2)], "damaged"),
    "stage-repeated": ([staged(b"a", 2), staged(b"a", 2)], "damaged"),
    "stage-0-after-stages": ([staged(b"a", 1), staged(b"a")], "damaged"),
    "paths-out-of-order": ([staged(b"b", 1), staged(b"a", 1)], "damaged"),
    "conflict-inside-a-file": ([staged(b"a"), staged(b"a/b", 2)], "inside a file"),
    "file-inside-a-conflict": ([staged(b"a", 2), staged(b"a/b")], "inside a file"),
    "assume-valid-flag": ([staged(b"a", 2, flags=0x8000)], "unsupported"),
    "extended-flag": ([staged(b"a", flags=0x4000)], "unsupported"),
}


@pytest.mark.parametrize("entries, why", DAMAGED.values(), ids=DAMAGED.keys())
def test_read_stages_refuses_a_damaged_index(entries, why, tgit, scratch):
    ok(tgit(scratch, "init"))
    write_index(scratch, build_index(*entries))
    with pytest.raises(TgitError, match=why):
        tindex.read_stages(scratch / ".tgit")


# --- add -----------------------------------------------------------------------

RESOLVED = text(b"resolved\n")

# id -> (files to write, paths to delete, the folder `add` runs in, its arguments)
ADDS = {
    "one-resolved-file": ({"both": RESOLVED}, [], ".", ["both"]),
    "markers-are-not-checked": ({}, [], ".", ["sp ace", "n\u00e4"]),
    "modify-delete-kept": ({}, [], ".", ["dm", "d/md"]),
    "file-gone-from-disk": ({}, ["dm", "both"], ".", ["dm", "both"]),
    "paths-without-a-file": ({}, [], ".", ["x-dd", "x-ua"]),
    "a-folder": ({"d/in": RESOLVED}, [], ".", ["d"]),
    "dot-in-a-subfolder": ({}, [], "d", ["."]),
    "a-deleted-folder": ({}, ["d"], ".", ["d"]),
    "dot-resolves-all": ({"both": RESOLVED}, ["aa", "x-au"], ".", ["."]),
}


@pytest.mark.parametrize("writes, deletes, cwd, args", ADDS.values(), ids=ADDS.keys())
def test_add_resolves_the_same_paths_as_git(writes, deletes, cwd, args, repos):
    for root in repos.roots:
        for name, data in writes.items():
            put(root, name, data)
        for name in deletes:
            remove(root, name)
    repos.git("add", *args, cwd=repos.twin / cwd)
    assert ok(repos.tgit(repos.scratch / cwd, "add", *args)) == b""
    assert ours(repos.git, repos.scratch, "ls-files", "-s") == repos.stages()
    repos.assert_prints(repos.stages(), "ls-files", "-s")


def test_git_commits_what_tgit_resolved(repos):
    for root in repos.roots:
        put(root, "both", RESOLVED)
        remove(root, "dm")
    ok(repos.tgit(repos.scratch, "add", "."))
    repos.git("add", ".", cwd=repos.twin)
    repos.git("commit", "-q", "-m", "x", cwd=repos.twin)
    ours(repos.git, repos.scratch, "commit", "-q", "-m", "x")
    head = ("rev-parse", "HEAD", "HEAD^1", "HEAD^2")
    assert ours(repos.git, repos.scratch, *head) == repos.expected(*head)


def file_becomes_folder(root):
    """The conflicted file `sp ace` is now a folder holding `x`."""
    remove(root, "sp ace")
    put(root, "sp ace/x", RESOLVED)


# id -> (the folder `add` runs in, its arguments): none of them covers `sp ace` itself
BELOW = {
    "the-file-inside": (".", ["sp ace/x"]),
    "with-a-resolvable-path": (".", ["aa", "sp ace/x"]),
    "from-inside-the-folder": ("sp ace", ["x"]),
    "dot-inside-the-folder": ("sp ace", ["."]),
}


@pytest.mark.parametrize("cwd, args", BELOW.values(), ids=BELOW.keys())
def test_adding_only_below_a_conflicted_path_is_refused(cwd, args, repos):
    """tgit rule: Git drops the conflict on `sp ace` here."""
    file_becomes_folder(repos.scratch)
    before = repos.state()
    result = repos.tgit(repos.scratch / cwd, "add", *args)
    assert_fatal(result)
    assert re.search(rb"sp ace(?![/\\\w])", result[2]), "the conflicted path itself is named"
    assert repos.state() == before
    assert not (repos.scratch / ".tgit" / "index.lock").exists()


@pytest.mark.parametrize("args", [["sp ace"], ["."], ["sp ace/x", "sp ace"]], ids=["name", "dot", "both-given"])
def test_adding_the_conflicted_path_that_became_a_folder_resolves_it(args, repos):
    for root in repos.roots:
        file_becomes_folder(root)
    repos.git("add", *args, cwd=repos.twin)
    assert ok(repos.tgit(repos.scratch, "add", *args)) == b""
    listed = ours(repos.git, repos.scratch, "ls-files", "-s")
    assert listed == repos.stages()
    assert b" 0\tsp ace/x\n" in listed and b"\tsp ace\n" not in listed


# --- ls-files ------------------------------------------------------------------


@pytest.mark.parametrize("cwd", [".", "d"])
@pytest.mark.parametrize("args", [["ls-files"], ["ls-files", "-s"]], ids=["names", "stages"])
def test_ls_files_lists_each_stage_like_git(args, cwd, repos):
    repos.assert_prints(repos.expected(*args, cwd=cwd), *args, cwd=cwd)


# --- status --------------------------------------------------------------------


def test_status_porcelain_matches_git(repos):
    expected = repos.expected("status", "--porcelain")
    codes = {line[:2] for line in expected.splitlines()}
    assert codes >= set(SEVEN.values()) | {b"M ", b"A ", b"D ", b" M", b"??"}
    repos.assert_prints(expected, "status", "--porcelain")


def test_status_porcelain_with_conflicted_files_edited_or_deleted_matches_git(repos):
    for root in repos.roots:
        remove(root, "both")
        remove(root, "d")  # d/in and d/md are conflicted
        put(root, "aa", RESOLVED)
        put(root, "x-dd", b"back again\n")  # no stage 0, yet not untracked
    repos.assert_prints(repos.expected("status", "--porcelain"), "status", "--porcelain")


def test_status_lists_conflicts_and_says_how_to_finish_or_give_up(repos):
    out = ok(repos.tgit(repos.scratch, "status"))
    assert b"Conflicts:" in out
    after = out.split(b"Conflicts:", 1)[1]
    names = (b"aa", b"bin", b"both", b"d/in", b"d/md", b"dm", b"sp ace", b"x-au", b"x-dd", b"x-ua")
    assert [name for name in names if name not in after] == []
    assert b"tgit commit --no-edit" in out
    assert b"tgit merge --abort" in out


def test_status_still_shows_the_merge_once_everything_is_resolved(repos):
    ours(repos.git, repos.scratch, "add", "-u")
    out = ok(repos.tgit(repos.scratch, "status"))
    assert b"Conflicts:" not in out
    assert b"tgit commit --no-edit" in out
    assert b"tgit merge --abort" in out


# --- diff ----------------------------------------------------------------------

DIFF = ("diff", "--no-renames", "--no-indent-heuristic")


def test_diff_staged_matches_git_with_conflicts_between_changes(repos):
    expected = repos.expected(*DIFF, "--staged")
    assert b"* Unmerged path aa\ndiff --git a/auto b/auto\n" in expected
    repos.assert_prints(expected, "diff", "--staged")


def test_diff_prints_unmerged_path_for_conflicts_in_path_order(repos):
    """Git shows a two-column diff here; ours is one line per conflicted path."""
    normal = {name: repos.expected(*DIFF, "--", name) for name in ("a0", "zz")}
    assert all(patch.startswith(b"diff --git ") for patch in normal.values())
    for name in CONFLICTED:
        normal[name] = b"* Unmerged path %s\n" % name.encode()  # raw, never quoted
    expected = b"".join(normal[name] for name in sorted(normal, key=str.encode))
    repos.assert_prints(expected, "diff")


# --- write-tree and commit -----------------------------------------------------


@pytest.mark.parametrize("args", [["write-tree"], ["commit", "-m", "x"]], ids=["write-tree", "commit"])
def test_unresolved_conflicts_stop_and_nothing_changes(args, repos):
    before = repos.state()
    result = repos.tgit(repos.scratch, *args)
    assert_fatal(result)
    assert [p for p in (b"aa", b"both", b"d/in", b"x-ua") if p not in result[2]] == []
    assert repos.state() == before
    assert not (repos.scratch / ".tgit" / "index.lock").exists()
