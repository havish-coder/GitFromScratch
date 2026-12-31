"""M5b part 2: `tgit gc`, `count-objects` and `verify-pack` (contract m5b.md, section 6).

`gc` deletes files, so the question everywhere is: is every object still there, with the same
content? Real Git is the judge (`git fsck`, `git cat-file`), unreachable objects included.

Parts, for `-k`: normal, keep, damage, taken, hooks, killed, held, beside, replay, hold,
promisor, dots, midx, twice, rounds, race, leftover, count, verify.
"""

import contextlib
import hashlib
import importlib
import io
import os
import random
import re
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from conftest import run_git
from test_packfile import Entry, build_idx, build_pack, checksummed, whole, writable
from test_packfile import KINDS as KIND_NUMBERS
from test_switch import pinned_env, tgit  # noqa: F401
from tgit import objects
from tgit.repo import init

# The number, then "1 object" or "<n> objects", then the sizes before and after.
LINE = re.compile(rb"packed (?=(\d+))(?:1 object|(?!1 )\d+ objects): (\d+) KiB -> (\d+) KiB\n")
NOTHING = b"nothing to pack\n"
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows keeps open files")


def packing():
    """Looked up inside the tests, so that each fails by itself while the module is missing."""
    return importlib.import_module("tgit.packing")


# --- looking at a repo ---------------------------------------------------------------


def git_in(repo, *args, **kwargs):
    return run_git(f"--git-dir={repo}", *args, cwd=repo.parent, **kwargs)


def loose(repo):
    found = (repo / "objects").glob("??/*")
    return sorted(p.parent.name + p.name for p in found if len(p.name) == 38)


def loose_path(repo, oid):
    return repo / "objects" / oid[:2] / oid[2:]


def packs(repo):
    return sorted((repo / "objects" / "pack").glob("pack-*.pack"))


def pack_folder(repo):
    folder = repo / "objects" / "pack"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def pack_names(pack):
    """The names in a pack, from its index, as Git reads it."""
    idx = pack.with_suffix(".idx").read_bytes()
    out = run_git("show-index", cwd=pack.parent, input=idx)
    return {line.split()[1].decode() for line in out.splitlines()}


def contents(repo):
    """{name: (kind, content)} of every object Git finds, reachable or not."""
    out = io.BytesIO(git_in(repo, "cat-file", "--batch-all-objects", "--batch"))
    found = {}
    while line := out.readline():
        oid, kind, size = line.decode().split()
        found[oid] = (kind, out.read(int(size)))
        out.read(1)
    return found


def check_intact(repo, truth):
    """Every object of `truth` is there with its content, for Git and for tgit."""
    with ThreadPoolExecutor(1) as pool:  # two gits side by side: starting one is slow
        fsck = pool.submit(git_in, repo, "fsck", "--full", "--strict")
        now = contents(repo)
        fsck.result()
    assert sorted(set(truth) - set(now)) == [], "Git misses objects"
    for oid, expected in truth.items():
        assert now[oid] == expected, oid
        assert objects.read_object(repo, oid) == expected, oid


def snapshot(repo):
    """{path below objects/: (bytes, time of change)} of every file."""
    top = repo / "objects"
    return {
        p.relative_to(top).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in top.rglob("*")
        if p.is_file()
    }


def check_nothing_deleted(repo, before):
    now = snapshot(repo)
    for name, (data, _) in before.items():
        assert name in now and now[name][0] == data, f"{name} was deleted or changed"


def temps(repo):
    folder = repo / "objects" / "pack"
    return sorted(p.name for p in folder.glob("tmp_*"))


# --- making repos --------------------------------------------------------------------

# Starting git and python is slow here, so what many tests use is built once and copied.
TEMPLATES, BUILT = [], {}


@pytest.fixture(scope="module", autouse=True)
def templates(tmp_path_factory):
    TEMPLATES[:] = [tmp_path_factory.mktemp("templates")]
    BUILT.clear()


def built_once(key, build):
    """(folder, what build(folder) returned), made at the first call."""
    if key not in BUILT:
        folder = TEMPLATES[0] / str(len(BUILT))
        folder.mkdir()
        BUILT[key] = folder, build(folder)
    return BUILT[key]


def blob(repo, data):
    return objects.write_object(repo, "blob", data)


def commit(repo, files, parent=None, number=0):
    tree = objects.write_tree(repo, {path: blob(repo, data) for path, data in files.items()})
    who = f"Ada <ada@example.com> {1700000000 + number} +0000"
    lines = [f"tree {tree}"] + ([f"parent {parent}"] if parent else [])
    lines += [f"author {who}", f"committer {who}", "", f"commit {number}", ""]
    return objects.write_object(repo, "commit", "\n".join(lines).encode())


def history(repo):
    """Nested folders, an empty file, binary bytes, an empty tree and unreachable objects."""
    text = b"".join(b"line %03d of a file that changes a little\n" % n for n in range(80))
    parent = None
    for number in range(3):
        files = {
            b"long.txt": text + b"version %d\n" % number,
            b"d/e/bin": bytes(range(256)) * 8,
            b"d/empty": b"",
        }
        parent = commit(repo, files, parent, number)
    (repo / "refs" / "heads" / "main").write_bytes(parent.encode() + b"\n")
    blob(repo, b"nobody points at me\n")
    objects.write_object(repo, "tree", b"")
    return parent


def add_pack(repo, names, remove=True):
    """Git packs exactly these loose objects; their loose files go. The path of the .pack."""
    folder = repo / "objects" / "pack"
    folder.mkdir(exist_ok=True)
    listed = "".join(oid + "\n" for oid in names).encode()
    out = git_in(repo, "pack-objects", "-q", str(folder / "pack"), input=listed)
    if remove:
        for oid in names:
            writable(loose_path(repo, oid))
            os.unlink(loose_path(repo, oid))
    return folder / f"pack-{out.decode().strip()}.pack"


def layout(folder, kind):
    """(repo, truth): all loose, loose and a pack, or several packs that overlap."""
    template, truth = built_once(kind, lambda new: build_layout(new, kind))
    shutil.copytree(template / ".tgit", folder / ".tgit")
    return folder / ".tgit", dict(truth)


def build_layout(folder, kind):
    repo = init(folder)
    history(repo)
    names = loose(repo)
    truth = contents(repo)
    if kind == "loose+pack":
        add_pack(repo, names[::2])
    elif kind == "loose+packs":
        add_pack(repo, names[0:4])
        add_pack(repo, names[4:9])
        add_pack(repo, names[2:6], remove=False)  # some are loose and packed, or twice packed
    elif kind == "packs":
        add_pack(repo, names[::2], remove=False)
        add_pack(repo, names)
    return truth


def some_blobs(repo, count, tag=b"blob"):
    return [blob(repo, b"%s %d\n" % (tag, n)) for n in range(count)]


def check_packed(repo, truth, new_names=None):
    """What a successful gc leaves: one pack with its index, nothing loose."""
    assert loose(repo) == []
    (pack,) = packs(repo)
    assert set(pack_folder(repo)) == {pack.name, pack.with_suffix(".idx").name}
    assert pack_names(pack) == set(truth if new_names is None else new_names)
    run_git("verify-pack", str(pack.with_suffix(".idx")), cwd=repo.parent)
    check_intact(repo, truth)
    return pack


def gc_ok(tgit, folder):
    code, out, err = tgit(folder, "gc")
    assert code == 0, err
    return out


def gc_fails(tgit, folder):
    code, out, err = tgit(folder, "gc")
    assert code == 128 and err.startswith(b"fatal: "), (code, out, err)
    assert not LINE.match(out)
    return err.decode("utf-8", "replace")


# --- the normal way ------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["loose", "loose+pack", "loose+packs", "packs"])
def test_normal_gc_packs_everything_into_one_pack(scratch, tgit, kind):
    repo, truth = layout(scratch, kind)
    files = [loose_path(repo, oid) for oid in loose(repo)]
    files += [p.with_suffix(suffix) for p in packs(repo) for suffix in (".pack", ".idx")]
    size_before = sum(p.stat().st_size for p in files)
    out = gc_ok(tgit, scratch)
    match = LINE.fullmatch(out)
    assert match, out
    pack = check_packed(repo, truth)
    assert int(match[1]) == len(truth)  # each object once, also if it was there twice
    assert int(match[2]) == size_before // 1024  # loose files, .pack and .idx
    size_after = pack.stat().st_size + pack.with_suffix(".idx").stat().st_size
    assert int(match[3]) == size_after // 1024


@pytest.mark.parametrize("data", [b"", b"one\n", bytes(range(256)) * 9000],
                         ids=["empty", "small", "binary-2MiB"])
def test_normal_gc_packs_a_single_loose_object(scratch, tgit, data):
    repo = init(scratch)
    blob(repo, data)
    truth = contents(repo)
    out = gc_ok(tgit, scratch)
    assert LINE.fullmatch(out) and out.startswith(b"packed 1 object: "), out
    check_packed(repo, truth)


@pytest.mark.parametrize("path", [".tgit", "sub/../.tgit", "absolute with .."])
def test_normal_gc_with_a_relative_path_or_one_with_dots(scratch, monkeypatch, path):
    module = packing()
    repo, truth = layout(scratch, "loose+packs")
    (scratch / "sub").mkdir()
    monkeypatch.chdir(scratch)
    given = scratch / "sub" / ".." / ".tgit" if path.startswith("absolute") else Path(path)
    line = module.gc(given)
    assert LINE.fullmatch(line.encode() + b"\n"), line
    check_packed(repo, truth)
    assert module.gc(given) == "nothing to pack"
    monkeypatch.chdir(scratch.anchor)


@pytest.mark.parametrize("kind", ["empty", "one pack", "after gc"])
def test_normal_nothing_to_pack_changes_nothing(scratch, tgit, kind):
    repo = init(scratch)
    if kind != "empty":
        history(repo)
        if kind == "one pack":
            add_pack(repo, loose(repo))
        else:
            gc_ok(tgit, scratch)
    before = snapshot(repo)
    assert gc_ok(tgit, scratch) == NOTHING
    assert snapshot(repo) == before


def git_made(folder):
    """A repo of real Git's, its files read-only, renamed to .tgit."""

    def git(*args, **kwargs):
        return run_git(*args, cwd=folder, **kwargs)

    git("init", "-q")
    (folder / "d" / "e").mkdir(parents=True)
    (folder / "d" / "e" / "f.bin").write_bytes(bytes(range(256)) * 4)
    (folder / "empty").write_bytes(b"")
    text = b"".join(b"line %03d\n" % n for n in range(300))
    for number in range(4):
        (folder / "long.txt").write_bytes(text + b"%d\n" % number)
        git("add", ".")
        # A submodule: the tree names a commit that isn't here.
        git("update-index", "--add", "--cacheinfo", f"160000,{'5' * 40},sub")
        git("commit", "-q", "-m", f"commit {number}")
    git("tag", "-a", "-m", "the first release", "v1")
    git("hash-object", "-w", "--stdin", input=b"unreachable\n")
    (folder / ".git").rename(folder / ".tgit")
    return folder / ".tgit"


def test_normal_gc_on_a_repo_that_git_made(scratch, tgit):
    repo = git_made(scratch)
    truth = contents(repo)
    assert {kind for kind, _ in truth.values()} == {"blob", "tree", "commit", "tag"}
    if os.name == "nt":
        assert not os.access(loose_path(repo, loose(repo)[0]), os.W_OK)
    out = gc_ok(tgit, scratch)
    assert LINE.fullmatch(out)[1] == b"%d" % len(truth)
    check_packed(repo, truth)


def test_normal_gc_after_git_repack(scratch, tgit):
    repo = git_made(scratch)
    git_in(repo, "repack", "-a", "-d", "-b", "-q")
    truth = contents(repo)
    assert len(packs(repo)) == 1 and len(loose(repo)) == 1  # the unreachable blob stayed
    assert any(name.endswith(".rev") for name in pack_folder(repo))
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    check_packed(repo, truth)


def test_normal_gc_leaves_a_single_git_pack_alone(scratch, tgit):
    repo = git_made(scratch)
    git_in(repo, "repack", "-a", "-d", "-q")
    for oid in loose(repo):
        writable(loose_path(repo, oid))
        os.unlink(loose_path(repo, oid))
    before = snapshot(repo)
    assert gc_ok(tgit, scratch) == NOTHING
    assert snapshot(repo) == before


def test_normal_tgit_commands_give_the_same_after_gc(scratch, tgit):
    def ok(*args):
        code, out, err = tgit(scratch, *args)
        assert code == 0, (args, err)
        return out

    ok("init")
    (scratch / "d").mkdir()
    for number in range(3):
        (scratch / "d" / "f").write_bytes(b"a\nb\nc\n" * 30 + b"%d\n" % number)
        ok("add", ".")
        ok("commit", "-m", f"c{number}")
    ok("switch", "-c", "side")
    (scratch / "g").write_bytes(bytes(range(256)))
    ok("add", ".")
    ok("commit", "-m", "side")
    ok("switch", "main")
    repo = scratch / ".tgit"
    truth = contents(repo)
    first = git_in(repo, "rev-parse", "main~2").decode().strip()
    commands = [
        ("log",), ("log", "--oneline", "--graph", "--all"), ("status", "--porcelain"),
        ("diff", first, "main"), ("branch",), ("merge-base", "main", "side"),
        *[("cat-file", flag, oid) for oid in sorted(truth) for flag in ("-t", "-s", "-p")],
    ]
    before = [ok(*command) for command in commands]
    ok("gc")
    check_packed(repo, truth)
    assert [ok(*command) for command in commands] == before
    ok("switch", "side")
    assert (scratch / "g").read_bytes() == bytes(range(256))
    ok("switch", "main")
    ok("merge", "side")
    (scratch / "new").write_bytes(b"after gc\n")
    ok("add", ".")
    ok("commit", "-m", "after gc")
    truth = contents(repo)
    assert loose(repo)
    ok("gc")  # a pack and loose objects again
    check_packed(repo, truth)


def test_normal_gc_with_loose_copies_of_the_pack_makes_a_new_one(scratch, tgit):
    """From the second time on the same objects give the same bytes, but never the same
    name."""
    repo, truth = layout(scratch, "loose")
    copies = {loose_path(repo, oid): loose_path(repo, oid).read_bytes() for oid in loose(repo)}
    gc_ok(tgit, scratch)
    made = []
    for _ in range(2):
        for path, data in copies.items():
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
        assert LINE.fullmatch(gc_ok(tgit, scratch))
        pack = check_packed(repo, truth)
        made.append((pack.name, pack.read_bytes()))
    assert made[0][1] == made[1][1]
    assert made[0][0] != made[1][0]


def test_normal_gc_leaves_files_that_are_no_objects_alone(scratch, tgit):
    repo, truth = layout(scratch, "loose")
    strays = [repo / "objects" / name for name in ("stray", "ab/junk", "ab/tmp_obj_x", "zz/note")]
    for path in strays:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"mine\n")
    gc_ok(tgit, scratch)
    assert all(path.read_bytes() == b"mine\n" for path in strays)
    assert loose(repo) == []
    check_intact(repo, truth)


# --- .keep ---------------------------------------------------------------------------


def kept_files(pack):
    return {p.name: p.read_bytes() for p in pack.parent.glob(pack.stem + ".*")}


@pytest.mark.parametrize("mark", [".keep", ".promisor"])
def test_keep_or_promisor_pack_stays_and_what_lies_only_in_it_is_not_packed(scratch, tgit, mark):
    repo = init(scratch)
    a, b, only_kept, d, e = some_blobs(repo, 5)
    truth = contents(repo)
    kept = add_pack(repo, [a, b, only_kept], remove=False)
    kept.with_suffix(mark).write_bytes(b"why it is kept\n")
    other = add_pack(repo, [b, e], remove=False)
    for oid in (b, only_kept, e):  # a: loose and kept. b: packed twice. d: loose alone
        writable(loose_path(repo, oid))
        os.unlink(loose_path(repo, oid))
    before = kept_files(kept)
    out = gc_ok(tgit, scratch)
    assert LINE.fullmatch(out)[1] == b"4"
    assert loose(repo) == [] and not other.exists()
    assert kept_files(kept) == before
    (new,) = [p for p in packs(repo) if p != kept]
    assert pack_names(new) == {a, b, d, e}
    assert set(pack_folder(repo)) == set(before) | {new.name, new.with_suffix(".idx").name}
    check_intact(repo, truth)


@pytest.mark.parametrize("mark", [".keep", ".promisor"])
def test_keep_or_promisor_pack_does_not_count_as_one_to_join(scratch, tgit, mark):
    """A kept pack and one other, nothing loose: nothing to do."""
    repo = init(scratch)
    names = some_blobs(repo, 4)
    kept = add_pack(repo, names[:2])
    kept.with_suffix(mark).write_bytes(b"")
    add_pack(repo, names[2:])
    truth = contents(repo)
    before = snapshot(repo)
    assert gc_ok(tgit, scratch) == NOTHING
    assert snapshot(repo) == before
    check_intact(repo, truth)


@pytest.mark.parametrize("mark", [".keep", ".promisor"])
def test_keep_or_promisor_pack_with_loose_copies_of_all_its_objects(scratch, tgit, mark):
    repo = init(scratch)
    names = some_blobs(repo, 4)
    truth = contents(repo)
    kept = add_pack(repo, names, remove=False)
    kept.with_suffix(mark).write_bytes(b"")
    before = kept_files(kept)
    assert LINE.fullmatch(gc_ok(tgit, scratch))[1] == b"4"
    assert loose(repo) == []
    assert kept_files(kept) == before
    check_intact(repo, truth)


# --- damage: an error that names it, and nothing is deleted --------------------------


def damaged_bytes(how, data):
    return {
        "cut": data[: len(data) // 2],
        "not zlib": b"not zlib at all",
        "empty": b"",
        "other content": zlib.compress(b"blob 6\0other\n"),
    }[how]


@pytest.mark.parametrize("how", ["cut", "not zlib", "empty", "other content"])
def test_damage_in_a_loose_object_ends_gc(scratch, tgit, how):
    repo, truth = layout(scratch, "loose+pack")
    bad = loose(repo)[len(loose(repo)) // 2]
    path = loose_path(repo, bad)
    writable(path)
    path.write_bytes(damaged_bytes(how, path.read_bytes()))
    before = snapshot(repo)
    assert bad in gc_fails(tgit, scratch)
    assert snapshot(repo) == before and temps(repo) == []


@pytest.mark.parametrize("how", ["a byte of an object", "cut pack", "index"])
def test_damage_in_a_pack_ends_gc(scratch, tgit, how):
    repo = init(scratch)
    names = [blob(repo, b"%d " % n * 200) for n in range(5)]
    pack = add_pack(repo, names[:3])
    idx = pack.with_suffix(".idx")
    target = idx if how == "index" else pack
    writable(target)
    data = bytearray(target.read_bytes())
    if how == "a byte of an object":
        data[len(data) // 2] ^= 1
    elif how == "cut pack":
        del data[len(data) // 2 :]
    else:
        data[1100] ^= 1  # in the names: the checksum of the index is wrong
    target.write_bytes(data)
    before = snapshot(repo)
    err = gc_fails(tgit, scratch)
    assert pack.stem in err or any(oid in err for oid in names[:3]), err
    assert snapshot(repo) == before and temps(repo) == []


def test_damage_an_index_with_a_wrong_name_ends_gc(scratch, tgit):
    """The index is well formed, but calls an object by a name it doesn't have."""
    repo = init(scratch)
    names = some_blobs(repo, 3)
    pack = add_pack(repo, names)
    idx = pack.with_suffix(".idx")
    writable(idx)
    old = bytes.fromhex(names[1])
    wrong = old[:-1] + bytes([old[-1] ^ 1])
    data = idx.read_bytes()[:-20].replace(old, wrong)
    idx.write_bytes(checksummed(data))
    blob(repo, b"a loose one\n")
    before = snapshot(repo)
    gc_fails(tgit, scratch)
    assert snapshot(repo) == before and temps(repo) == []


# --- steps 4 and 5: the new pack is not what it should be ----------------------------


def test_taken_an_object_missing_from_the_written_pack_ends_gc(scratch, tgit, monkeypatch):
    """Step 4: the names of the new pack are compared with those listed."""
    module = packing()
    repo, truth = layout(scratch, "loose+packs")
    real = module.stream
    monkeypatch.setattr(module, "stream", lambda repo, listed: real(repo, list(listed)[1:]))
    before = snapshot(repo)
    gc_fails(tgit, scratch)
    check_nothing_deleted(repo, before)
    assert temps(repo) == []
    check_intact(repo, truth)


@pytest.mark.parametrize("gone", [[".pack"], [".idx"], [".pack", ".idx"]], ids="".join)
def test_taken_new_pack_disappears_after_keep(scratch, tgit, monkeypatch, gone):
    """Step 5: an antivirus takes the new file. Nothing may be deleted then."""
    module = packing()
    repo, truth = layout(scratch, "loose+packs")
    real, took = module.keep, []

    def keep(*args, **kwargs):
        path = Path(real(*args, **kwargs))
        for suffix in gone:
            took.append(path.with_suffix(suffix))
            writable(took[-1])
            os.unlink(took[-1])
        return path

    monkeypatch.setattr(module, "keep", keep)
    before = snapshot(repo)
    gc_fails(tgit, scratch)
    assert took
    check_nothing_deleted(repo, before)
    assert temps(repo) == []
    check_intact(repo, truth)
    monkeypatch.setattr(module, "keep", real)
    gc_ok(tgit, scratch)
    check_intact(repo, truth)


# --- hooks on the file system, in a process of its own -------------------------------

# argv: the .tgit folder, the log, and the kill point ("before 3", "after 3" or "no").
# Every rename, delete and fsync is one event. The wrappers go in before tgit is imported.
CHILD = r"""
import os, sys
repo, log, point = sys.argv[1:4]
objects = os.path.normcase(os.path.abspath(os.path.join(repo, "objects")))
when, _, number = point.partition(" ")
count = 0

def inside(path):
    path = os.path.normcase(os.path.abspath(os.fsdecode(path)))
    return path.startswith(objects + os.sep)

def hook(name, real):
    def call(*args, **kwargs):
        global count
        paths = () if name == "fsync" else args[: 2 if name in ("replace", "rename") else 1]
        if name != "fsync" and not any(inside(p) for p in paths):
            return real(*args, **kwargs)
        count += 1
        mine = count
        with open(log, "ab") as f:
            words = [name] + [os.path.relpath(os.fsdecode(p), objects) for p in paths]
            f.write("\t".join(words).replace("\\", "/").encode() + b"\n")
        if when == "before" and mine == int(number):
            os._exit(99)
        try:
            return real(*args, **kwargs)
        finally:
            if when == "after" and mine == int(number):
                os._exit(99)
    return call

for name in ("replace", "rename", "unlink", "remove", "fsync"):
    setattr(os, name, hook(name, getattr(os, name)))
from tgit.cli import main
sys.exit(main(["gc"]))
"""


def child(repo, log, point="no"):
    return subprocess.run(
        [sys.executable, "-c", CHILD, str(repo), str(log), point],
        cwd=repo.parent, capture_output=True, timeout=60,
    )


def kill_repo(folder):
    """Few objects, so that few moments: three loose ones and two packs."""
    folder.mkdir()
    repo = init(folder)
    head = commit(repo, {b"d/f": b"one\n", b"g": b""})
    (repo / "refs" / "heads" / "main").write_bytes(head.encode() + b"\n")
    names = loose(repo)
    add_pack(repo, names[:1])
    add_pack(repo, names[1:2])
    some_blobs(repo, 2, b"unreachable")
    return repo


def events(tmp_path):
    repo = kill_repo(tmp_path / "count")
    old = {p.name for p in packs(repo)}
    result = child(repo, tmp_path / "count.log")
    assert result.returncode == 0, result.stderr
    lines = (tmp_path / "count.log").read_text().splitlines()
    return old, [line.split("\t") for line in lines]


def is_loose(path):
    return bool(re.fullmatch("[0-9a-f]{2}/[0-9a-f]{38}", path))


def test_hooks_the_pack_is_on_disk_before_anything_is_deleted(tmp_path):
    """Rule 3, and the order of step 6: of an old pack first the .pack."""
    old, seen = events(tmp_path)

    def first(test):
        found = [n for n, event in enumerate(seen) if test(event)]
        assert found, seen
        return found[0]

    def into(suffix):
        return first(lambda e: e[0] in ("replace", "rename") and e[-1].endswith(suffix)
                     and e[-1].startswith("pack/pack-"))

    deletes = ("unlink", "remove")
    pack_in, idx_in = into(".pack"), into(".idx")
    assert [e[0] for e in seen[:pack_in]].count("fsync") >= 2, seen  # pack and index
    assert pack_in < idx_in
    assert idx_in < first(lambda e: e[0] in deletes and is_loose(e[1]))
    for name in old:
        gone = first(lambda e: e[0] in deletes and e[1] == f"pack/{name}")
        index = first(lambda e: e[0] in deletes and e[1] == f"pack/{name[:-5]}.idx")
        assert idx_in < gone < index, seen


@pytest.mark.parametrize("op", ["replace", "unlink", "fsync"])
def test_killed_at_each_step_loses_nothing_and_the_next_gc_works(tmp_path, tgit, op):
    old_names, seen = events(tmp_path)
    ops = {"replace": ("replace", "rename"), "unlink": ("unlink", "remove"), "fsync": ("fsync",)}
    numbers = [n for n, event in enumerate(seen, 1) if event[0] in ops[op]]
    if op == "unlink":  # loose files are all alike: the first, a middle and the last one
        alike = [n for n in numbers if is_loose(seen[n - 1][1])]
        skip = set(alike) - {alike[0], alike[len(alike) // 2], alike[-1]}
        second = max(old_names)[:-5]  # the two old packs are alike too
        numbers = [n for n in numbers if n not in skip and second not in seen[n - 1][1]]
    assert numbers, seen
    points = [f"before {n}" for n in numbers]
    if op == "replace":
        points += [f"after {n}" for n in numbers]
    else:  # after a delete or an fsync is as before the next step, but for the last one
        points.append(f"after {numbers[-1]}")

    template = kill_repo(tmp_path / "template")

    def kill(point):
        folder = tmp_path / point.replace(" ", "-")
        shutil.copytree(template, folder / ".tgit")
        repo = folder / ".tgit"
        truth = contents(repo)
        old = [p.name for p in packs(repo)]
        result = child(repo, tmp_path / (point + ".log"), point)
        return point, repo, truth, old, result

    with ThreadPoolExecutor(2) as pool:
        runs = list(pool.map(kill, points))
    for point, repo, truth, old, result in runs:
        where = f"killed {point} {seen[int(point.split()[1]) - 1]}"
        assert result.returncode == 99, (where, result.returncode, result.stderr)
        check_intact(repo, truth)
        left = pack_folder(repo)
        # Killed between its two renames: a pack without index, under a name that no later
        # gc will use. Git and tgit don't see it.
        lone = {n for n in left if n.endswith(".pack") and n[:-5] + ".idx" not in left}
        assert len(lone) <= 1 and not lone & set(old), (where, left)
        for name in old:  # the .pack goes first, so no pack is left without its index
            assert name not in left or name[:-5] + ".idx" in left, (where, left)
        again = gc_ok(tgit, repo.parent)
        assert loose(repo) == [], where
        left = pack_folder(repo)
        found = [n for n in left if n.startswith("pack-") and n.endswith(".pack") and n not in lone]
        held_by_it = [n for n in found if n[:-5] + ".keep" in left]
        assert len(found) - len(held_by_it) <= 1 and len(held_by_it) <= 1, (where, left)
        assert found and all(n[:-5] + ".idx" in left for n in found), (where, left)
        if any(n.endswith(".keep") for n in left):  # the killed one's: a day later it is nobody's
            for path in (repo / "objects" / "pack").glob("*.keep"):
                age(path)
            again = gc_ok(tgit, repo.parent)
            left = pack_folder(repo)
            found = [n for n in left if n.endswith(".pack") and n not in lone]
        check_intact(repo, truth)
        assert not any(n.endswith(".keep") for n in left), (where, left)
        assert len(found) == 1 and found[0][:-5] + ".idx" in left, (where, left)
        if again != NOTHING:  # otherwise a leftover index may stay
            orphans = [n for n in left if n.endswith(".idx") and n[:-4] + ".pack" not in left]
            assert orphans == [], (where, left)


# --- files that can't be deleted -----------------------------------------------------


@contextlib.contextmanager
def held(*paths):
    """Open for reading, so that Windows refuses to delete them."""
    files = [open(path, "rb") for path in paths]
    try:
        yield
    finally:
        for file in files:
            file.close()


@windows_only
def test_held_loose_files_stay_without_error_or_waiting(scratch, tgit):
    repo = init(scratch)
    names = some_blobs(repo, 40)
    truth = contents(repo)
    start = time.monotonic()
    with held(*[loose_path(repo, oid) for oid in names]):
        assert LINE.fullmatch(gc_ok(tgit, scratch))
        assert loose(repo) == sorted(names)
    assert time.monotonic() - start < 12  # 40 times half a second would be 20
    check_intact(repo, truth)
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    check_packed(repo, truth)


@windows_only
@pytest.mark.parametrize("suffix", [".pack", ".idx"])
def test_held_file_of_an_old_pack(scratch, tgit, suffix):
    repo = init(scratch)
    names = some_blobs(repo, 6)
    truth = contents(repo)
    first = add_pack(repo, names[:3])
    second = add_pack(repo, names[3:5])
    with held(first.with_suffix(suffix)):
        assert LINE.fullmatch(gc_ok(tgit, scratch))
        assert loose(repo) == [] and not second.exists()
        assert first.with_suffix(".idx").exists()  # a held .pack keeps its index
        assert first.exists() == (suffix == ".pack")
        check_intact(repo, truth)
    blob(repo, b"work for the next one\n")
    truth = contents(repo)
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    check_packed(repo, truth)


# --- real Git at the same time -------------------------------------------------------

GIT_BESIDE = {
    "gc": ("gc", "--quiet"),
    "repack": ("repack", "-a", "-d", "-q"),
    "gc-no-cruft": ("gc", "--quiet", "--no-cruft"),
}


def build_gits_pack(folder):
    """A history whose reachable objects lie in a pack P that Git made, some of them loose
    too, and unreachable ones only loose. With one thread Git makes P again, byte for byte."""
    repo = init(folder)
    history(repo)
    git_in(repo, "config", "pack.threads", "1")
    copies = {oid: loose_path(repo, oid).read_bytes() for oid in loose(repo)}
    git_in(repo, "repack", "-a", "-d", "-q")
    (pack,) = packs(repo)
    for oid in sorted(pack_names(pack))[::2]:
        loose_path(repo, oid).parent.mkdir(exist_ok=True)
        loose_path(repo, oid).write_bytes(copies[oid])
    assert set(loose(repo)) - pack_names(pack), "nothing is only loose"
    return contents(repo)


def gits_pack(folder):
    template, truth = built_once("gits pack", build_gits_pack)
    shutil.copytree(template / ".tgit", folder / ".tgit")
    return folder / ".tgit", dict(truth)


def one_pack_after_the_next_gc(tgit, repo, truth):
    check_intact(repo, truth)  # git fsck --full too
    gc_ok(tgit, repo.parent)
    assert loose(repo) == [] and len(packs(repo)) == 1, pack_folder(repo)
    check_intact(repo, truth)


@pytest.mark.parametrize("command", GIT_BESIDE)
@pytest.mark.parametrize("moment", ["keep after", "delete 1", "delete .pack"])
def test_beside_real_git_runs_in_the_middle_of_gc(scratch, tgit, command, moment):
    """Without the .keep Git can write P again under its name and delete our pack, while we
    delete P: then nothing is left."""
    repo, truth = gits_pack(scratch)
    with pytest.MonkeyPatch.context() as patch:
        done = at_moment(patch, moment, lambda: git_in(repo, *GIT_BESIDE[command]))
        code, out, err = tgit(scratch, "gc")
    assert done, (moment, "was never reached", out, err)
    check_intact(repo, truth)
    assert code == 0, err  # our pack is held: nothing can stop us
    one_pack_after_the_next_gc(tgit, repo, truth)


def build_replay(folder, kind):
    """(truth, names of the packs Git lists, its result as {file name: bytes}). Git's run is
    done on a copy, so that it can be played again at any moment."""
    repo = init(folder)
    truth = build_gits_pack(folder) if kind == "old name" else None
    if kind == "new name":
        history(repo)
        git_in(repo, "config", "pack.threads", "1")
        names = loose(repo)
        truth = contents(repo)
        add_pack(repo, names[::2])
        add_pack(repo, names[1::2])
    listed = [p.name for p in packs(repo)]
    shutil.copytree(repo, folder / "copy")
    git_in(folder / "copy", "repack", "-a", "-d", "-q")
    (made,) = packs(folder / "copy")
    assert (made.name in listed) == (kind == "old name"), (listed, made.name)
    result = {made.with_suffix(s).name: made.with_suffix(s).read_bytes()
              for s in (".pack", ".idx")}
    return truth, listed, result


def replay_git(repo, listed, result):
    """What `git repack -a -d` does after packing: put its pack in place (one that has the
    name stays), delete the packs it had listed, then the loose objects that are packed."""
    folder = repo / "objects" / "pack"
    for name, data in result.items():
        if not (folder / name).exists():
            (folder / "tmp_replay").write_bytes(data)
            os.replace(folder / "tmp_replay", folder / name)
    for name in listed:
        if name not in result:
            for path in (folder / name, (folder / name).with_suffix(".idx")):
                if path.exists():
                    writable(path)
                    os.unlink(path)
    (made,) = [folder / name for name in result if name.endswith(".pack")]
    for oid in pack_names(made):
        if loose_path(repo, oid).exists():
            writable(loose_path(repo, oid))
            os.unlink(loose_path(repo, oid))


@pytest.mark.parametrize("kind", ["old name", "new name"])
@pytest.mark.parametrize("moment", ["delete .pack", "after the end"])
def test_replay_git_listed_before_our_pack_and_goes_on_later(scratch, tgit, kind, moment):
    template, (truth, listed, result) = built_once(
        ("replay", kind), lambda new: build_replay(new, kind)
    )
    shutil.copytree(template / ".tgit", scratch / ".tgit")
    repo = scratch / ".tgit"
    with pytest.MonkeyPatch.context() as patch:
        done = [] if moment == "after the end" else at_moment(
            patch, moment, lambda: replay_git(repo, listed, result))
        code, _, err = tgit(scratch, "gc")
    assert code == 0, err
    if moment == "after the end":
        replay_git(repo, listed, result)
    else:
        assert done, (moment, "was never reached")
    one_pack_after_the_next_gc(tgit, repo, truth)


# --- the .keep of a gc ----------------------------------------------------------------

HOLD = b"held by tgit gc\n"


def age(path, days=2):
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))


def keeps(repo):
    return {p.name: p.read_bytes() for p in (repo / "objects" / "pack").glob("*.keep")}


def test_hold_the_keep_is_there_before_the_pack_and_until_the_last_delete(scratch, tgit):
    repo, truth = layout(scratch, "loose+packs")
    orphan_of(repo, loose(repo)[:2])  # so that step 7 deletes something too
    seen, new = [], []
    real_replace, real_unlink = os.replace, os.unlink

    def held_now():
        return new and keeps(repo) == {Path(new[0]).with_suffix(".keep").name: HOLD}

    def replace(source, target, *args, **kwargs):
        if Path(os.fsdecode(target)).match("pack-*.pack"):
            new.append(Path(os.fsdecode(target)))
            assert held_now(), ("the pack appears without its .keep", keeps(repo))
        return real_replace(source, target, *args, **kwargs)

    def unlink(path, *args, **kwargs):
        file = Path(os.fsdecode(path))
        own = file.suffix == ".keep" or file.name.startswith("tmp_")
        if "objects" in file.parts and file.exists() and not own:
            seen.append((file.name, bool(held_now())))
        return real_unlink(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "replace", replace)
        patch.setattr(os, "unlink", unlink)
        gc_ok(tgit, scratch)
    assert new and seen and all(held for _, held in seen), seen
    assert seen[-1][0].endswith(".idx"), seen  # step 7 was watched too
    assert keeps(repo) == {}
    check_packed(repo, truth)


@pytest.mark.parametrize("error", ["in step 5", "in the middle of step 6"])
def test_hold_no_keep_is_left_after_an_error(scratch, tgit, monkeypatch, error):
    module = packing()
    repo, truth = layout(scratch, "loose+packs")
    real_keep, real_unlink, made, deletes = module.keep, os.unlink, [], []

    def keep(*args, **kwargs):
        made.append(Path(real_keep(*args, **kwargs)))
        assert keeps(repo) == {made[0].with_suffix(".keep").name: HOLD}
        if error == "in step 5":
            os.unlink(made[0])
        return made[0]

    def unlink(path, *args, **kwargs):
        file = Path(os.fsdecode(path))
        if made and "objects" in file.parts and file.suffix not in (".keep", ".pack"):
            deletes.append(file.name)
            if error != "in step 5" and len(deletes) == 3:
                raise KeyboardInterrupt("stopped here")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(module, "keep", keep)
    monkeypatch.setattr(os, "unlink", unlink)
    if error == "in step 5":
        gc_fails(tgit, scratch)
    else:
        with pytest.raises(KeyboardInterrupt):
            module.gc(repo)
        assert len(deletes) == 3
    assert made and keeps(repo) == {}
    check_intact(repo, truth)


def held_pack(scratch, content):
    """Two packs, the first with a .keep of this content: (repo, truth, the kept .pack)."""
    repo = init(scratch)
    names = some_blobs(repo, 6)
    truth = contents(repo)
    first = add_pack(repo, names[:3])
    add_pack(repo, names[3:5])
    first.with_suffix(".keep").write_bytes(content)
    return repo, truth, first


def test_hold_a_young_keep_of_a_killed_gc_is_respected(scratch, tgit):
    repo, truth, kept = held_pack(scratch, HOLD)
    age(kept.with_suffix(".keep"), days=0.9)
    before = kept_files(kept)
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    assert kept_files(kept) == before and len(packs(repo)) == 2
    check_intact(repo, truth)


@pytest.mark.parametrize("loose_too", [True, False], ids=["loose-objects", "packs-only"])
def test_hold_an_old_keep_of_a_killed_gc_is_deleted_and_the_pack_joined(scratch, tgit, loose_too):
    repo, truth, kept = held_pack(scratch, HOLD)
    if not loose_too:
        for oid in loose(repo):
            add_pack(repo, [oid])
    age(kept.with_suffix(".keep"), days=1.1)
    lonely = kept.parent / f"pack-{'ab' * 20}.keep"  # killed before the pack appeared
    lonely.write_bytes(HOLD)
    age(lonely)
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    assert not kept.exists() and keeps(repo) == {}
    check_packed(repo, truth)


@pytest.mark.parametrize("content", [b"", b"held by tgit gc", b"held by tgit gc\nand by me\n",
                                     b"mine\n"], ids=["empty", "no-newline", "longer", "text"])
def test_hold_an_old_keep_of_the_user_always_stays(scratch, tgit, content):
    repo, truth, kept = held_pack(scratch, content)
    age(kept.with_suffix(".keep"), days=400)
    before = kept_files(kept)
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    assert kept_files(kept) == before
    check_intact(repo, truth)


@pytest.mark.parametrize("suffix", [".pack", ".idx"])
def test_taken_new_pack_disappears_in_the_middle_of_step_6(scratch, tgit, monkeypatch, suffix):
    """The antivirus takes it after the third delete: nothing more is deleted."""
    module = packing()
    repo, truth = layout(scratch, "loose+packs")
    real_keep, real_unlink, made, deleted = module.keep, os.unlink, [], []
    quarantine = scratch / "quarantine"

    def keep(*args, **kwargs):
        made.append(Path(real_keep(*args, **kwargs)))
        return made[0]

    def unlink(path, *args, **kwargs):
        file = Path(os.fsdecode(path))
        real_delete = (made and "objects" in file.parts and file.exists()
                       and file.suffix != ".keep" and not file.name.startswith("tmp_"))
        real_unlink(path, *args, **kwargs)
        if real_delete:
            deleted.append(file.relative_to(repo / "objects").as_posix())
            if len(deleted) == 3:
                writable(made[0].with_suffix(suffix))
                os.replace(made[0].with_suffix(suffix), quarantine)

    monkeypatch.setattr(module, "keep", keep)
    monkeypatch.setattr(os, "unlink", unlink)
    before = snapshot(repo)
    err = gc_fails(tgit, scratch)
    assert made[0].stem in err, err
    assert len(deleted) == 3, deleted
    now = snapshot(repo)
    assert [n for n in before if n not in now] == sorted(deleted, key=list(before).index)
    assert keeps(repo) == {}
    os.replace(quarantine, made[0].with_suffix(suffix))  # the antivirus gives it back
    check_intact(repo, truth)


@pytest.mark.parametrize("moment", ["keep after", "delete .pack"])
def test_hold_a_keep_that_somebody_adds_during_gc_keeps_the_pack(scratch, tgit, moment):
    repo = init(scratch)
    names = some_blobs(repo, 9)
    truth = contents(repo)
    old = [add_pack(repo, names[n : n + 3]) for n in (0, 3, 6)]
    marked, before = [], {}

    def mark():
        # The last one by name that is still there: its turn to be deleted hasn't come.
        pack = max(p for p in old if p.exists())
        pack.with_suffix(".keep").write_bytes(b"keep this one\n")
        marked.append(pack)
        before.update(kept_files(pack))

    some_blobs(repo, 1, b"a loose one")
    truth = contents(repo)
    with pytest.MonkeyPatch.context() as patch:
        done = at_moment(patch, moment, mark)
        code, _, err = tgit(scratch, "gc")
    assert done and code == 0, (moment, err)
    assert kept_files(marked[0]) == before
    assert [p for p in old if p.exists()] == marked
    check_intact(repo, truth)


@pytest.mark.parametrize("kept", ["a.b", "a"])
def test_dots_in_a_pack_name_belong_to_the_name(scratch, tgit, kept):
    repo = init(scratch)
    names = some_blobs(repo, 6)
    truth = contents(repo)
    made = {}
    for stem, some in (("a", names[:3]), ("a.b", names[3:])):
        pack = add_pack(repo, some)
        for suffix in (".pack", ".idx"):
            os.replace(pack.with_suffix(suffix), pack.parent / f"pack-{stem}{suffix}")
        made[stem] = pack.parent / f"pack-{stem}.pack"
    folder = made["a"].parent
    (folder / f"pack-{kept}.keep").write_bytes(b"")
    other = "a" if kept == "a.b" else "a.b"

    def of(stem):
        return {suffix: (folder / f"pack-{stem}{suffix}").read_bytes()
                for suffix in (".pack", ".idx", ".keep")
                if (folder / f"pack-{stem}{suffix}").exists()}

    before = of(kept)
    assert len(before) == 3
    some_blobs(repo, 1, b"work")
    truth = contents(repo)
    gc_ok(tgit, scratch)
    assert of(kept) == before
    assert of(other) == {}
    check_intact(repo, truth)


@pytest.mark.parametrize("flags", [[], ["--bitmap"]], ids=["plain", "bitmap"])
def test_midx_of_git_is_no_problem(scratch, tgit, flags):
    repo, truth = layout(scratch, "loose")
    names = loose(repo)
    add_pack(repo, names[::2])
    add_pack(repo, names[1::2])
    git_in(repo, "multi-pack-index", "write", *flags)
    folder = repo / "objects" / "pack"
    assert len(list(folder.glob("multi-pack-index*"))) == 1 + len(flags), pack_folder(repo)
    git_in(repo, "fsck", "--full")
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    assert list(folder.glob("multi-pack-index*")) == []
    check_packed(repo, truth)


# --- Git's index over several packs, written while gc deletes ------------------------


def midx_files(repo):
    return sorted(p.name for p in (repo / "objects" / "pack").glob("multi-pack-index*"))


def test_midx_that_git_writes_while_gc_deletes_is_deleted_too(scratch, tgit):
    """It names the old packs and ours. Left there, `git multi-pack-index expire` takes our
    pack for one that nothing needs, since the old ones have all its objects."""
    module = packing()
    repo, truth = layout(scratch, "packs")
    real_keep = module.keep

    def keep(*args, **kwargs):
        new = real_keep(*args, **kwargs)
        age(new)  # Git takes an object that two packs have from the younger one
        return new

    def write():
        git_in(repo, "multi-pack-index", "write")
        assert midx_files(repo) and len(packs(repo)) == 3, pack_folder(repo)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "keep", keep)
        done = at_moment(patch, "delete .pack", write)
        code, out, err = tgit(scratch, "gc")
    assert done and code == 0, err
    left = midx_files(repo)
    git_in(repo, "multi-pack-index", "expire")
    check_intact(repo, truth)  # git fsck --full exits with 0
    assert left == []


def test_midx_folder_of_an_incremental_index_is_deleted(scratch, tgit):
    repo, truth = layout(scratch, "packs")
    made = git_in(repo, "multi-pack-index", "write", "--incremental", check=False)
    if made.returncode:
        pytest.skip("this Git has no incremental multi-pack-index")
    assert (repo / "objects" / "pack" / "multi-pack-index.d").is_dir(), pack_folder(repo)
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    assert midx_files(repo) == []
    check_packed(repo, truth)


# --- step 5: the new pack is there, but not with everything ----------------------------


@pytest.mark.parametrize("how", ["a smaller pack", "a smaller index", "no index", "no pack"])
def test_taken_step_5_sees_it_before_anything_is_deleted(scratch, tgit, monkeypatch, how):
    module = packing()
    repo, truth = layout(scratch, "loose+packs")
    some = [whole(kind, data) for kind, data in list(truth.values())[1:]]
    real_keep, made = module.keep, []

    def keep(*args, **kwargs):
        new = Path(real_keep(*args, **kwargs))
        made.append(new)
        idx = new.with_suffix(".idx")
        data, rows = build_pack(some)
        if how == "a smaller pack":
            new.write_bytes(data)
        if how.startswith("a smaller"):
            idx.write_bytes(build_idx(rows, data[-20:]))
        else:
            os.unlink(idx if how == "no index" else new)
        return new

    monkeypatch.setattr(module, "keep", keep)
    before = snapshot(repo)
    err = gc_fails(tgit, scratch)
    assert made and made[0].stem in err, err
    if how != "a smaller index":  # that one doesn't fit its pack: the error says so
        assert "is not there with all objects: nothing was deleted" in err, err
    check_nothing_deleted(repo, before)
    if how.startswith("no"):  # otherwise the pack that was spoiled is still there
        check_intact(repo, truth)


# --- names of packs ------------------------------------------------------------------


def test_names_loose_packs_of_git_maintenance_are_read_and_joined(scratch, tgit):
    def ok(*args):
        code, out, err = tgit(scratch, *args)
        assert code == 0, (args, err)
        return out

    repo = git_made(scratch)
    truth = contents(repo)
    commits = sorted(oid for oid, (kind, _) in truth.items() if kind == "commit")
    commands = [("log",), ("log", "--oneline")]
    commands += [("log", "--oneline", oid[:8]) for oid in commits]  # short hashes
    commands += [("cat-file", flag, oid) for oid in sorted(truth) for flag in ("-t", "-p")]
    before = [ok(*command) for command in commands]

    def maintenance():  # the first run packs, the second deletes what is packed
        for _ in range(2):
            git_in(repo, "maintenance", "run", "--task=loose-objects", "--quiet")

    maintenance()
    later = blob(repo, b"written between two runs\n")
    maintenance()
    folder = repo / "objects" / "pack"
    made = sorted(folder.glob("*.pack"))
    assert loose(repo) == [] and len(made) == 2, pack_folder(repo)
    assert all(path.name.startswith("loose-") for path in made), made
    assert [ok(*command) for command in commands] == before
    assert objects.starting_with(repo, later[:8]) == [later]
    truth = contents(repo)
    assert LINE.fullmatch(ok("gc"))
    assert [p for p in made if p.exists()] == []
    check_packed(repo, truth)
    assert [ok(*command) for command in commands] == before


def test_names_with_a_dot_in_front_are_neither_read_nor_deleted(scratch, tgit):
    """A `git repack` at work names its files so."""
    repo, truth = layout(scratch, "loose+packs")
    other = init(scratch / "other")
    only_there = blob(other, b"only in the pack that is being written\n")
    made = add_pack(other, [only_there])
    folder = repo / "objects" / "pack"
    hidden = [folder / f".tmp-1-pack-x{suffix}" for suffix in (".pack", ".idx")]
    for path in hidden:
        shutil.copyfile(made.with_suffix(path.suffix), path)
        age(path, days=400)
    data = [path.read_bytes() for path in hidden]
    code, _, _ = tgit(scratch, "cat-file", "-t", only_there)
    assert code != 0 and not objects.has(repo, only_there)
    assert LINE.fullmatch(gc_ok(tgit, scratch))[1] == b"%d" % len(truth)
    assert [path.read_bytes() for path in hidden] == data
    assert not objects.has(repo, only_there)
    check_intact(repo, truth)


# --- two at the same time ------------------------------------------------------------


def other_gc(folder):
    result = subprocess.run(
        [sys.executable, "-m", "tgit", "gc"], cwd=folder, capture_output=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def at_moment(patch, moment, action):
    """Call `action` once, just before (or after) one step of the gc in this process."""
    done = []

    def once():
        if not done:
            done.append(True)
            action()

    if moment.startswith("delete"):
        which, count = moment.split()[1], [0]
        wanted = 1 if which == ".pack" else int(which)

        def hook(real):
            def call(path, *args, **kwargs):
                name = Path(os.fsdecode(path))
                if ("objects" in name.parts and not name.name.startswith("tmp_")
                        and (which != ".pack" or name.match("pack-*.pack"))):
                    count[0] += 1
                    if count[0] == wanted:
                        once()
                return real(path, *args, **kwargs)

            return call

        # A pack of Git's is read-only, and Windows doesn't delete such a file. So for a
        # .pack the moment is before `gc` takes that off: what Git writes anew then goes too.
        for name in ["chmod"] if which == ".pack" else ["unlink", "remove"]:
            patch.setattr(os, name, hook(getattr(os, name)))
    else:
        name, when = moment.split()
        module = packing()
        real = getattr(module, name)

        def call(*args, **kwargs):
            if when == "before":
                once()
            result = real(*args, **kwargs)
            if when == "after":
                once()
            return result

        patch.setattr(module, name, call)
    return done


@pytest.mark.parametrize("moment", ["stream before", "delete .pack"])
def test_twice_a_second_gc_in_a_process_of_its_own(scratch, tgit, moment):
    packing()
    repo, truth = layout(scratch, "loose+packs")
    ran = []

    def between():
        ran.append(other_gc(scratch))

    with pytest.MonkeyPatch.context() as patch:
        done = at_moment(patch, moment, between)
        code, out, err = tgit(scratch, "gc")
    assert done and ran, (moment, "was never reached", out, err)
    if moment == "stream before":  # its sources vanish while it writes: it may give up
        assert code == 0 or clear_fatal(code, err), err
    else:
        assert code == 0, err
    check_intact(repo, truth)
    gc_ok(tgit, scratch)
    check_packed(repo, truth)


def clear_fatal(code, err):
    return code == 128 and err.startswith(b"fatal: ") and b"[Errno" not in err


# What a gc calls on its way, in the module that looks the name up.
STEPS = {
    "tgit.packing": ("_clean", "_loose", "_hints", "stream", "_used_again", "_copied", "check",
                     "keep", "_delete_old", "_delete_orphans", "_total"),
    "tgit.packfile": ("look_again",),
    "tgit.objects": ("size", "read_object"),
    "os": ("fsync", "replace", "unlink"),
}


def hook_steps(patch, reached):
    """`reached(label)` before every call of STEPS, and after `keep`."""

    def hook(name, real):
        def call(*args, **kwargs):
            label = name
            if name == "unlink":
                path = Path(os.fsdecode(args[0]))
                if "objects" not in path.parts:
                    return real(*args, **kwargs)
                kind = path.suffix or "loose"
                label = "unlink " + ("temporary" if path.name.startswith("tmp_") else kind)
            reached(label)
            result = real(*args, **kwargs)
            if name == "keep":
                reached("keep after")
            return result

        return call

    for module_name, names in STEPS.items():
        module = importlib.import_module(module_name)
        for name in names:
            patch.setattr(module, name, hook(name, getattr(module, name)))


def test_twice_a_second_gc_at_every_step_of_the_first(tmp_path, tgit):
    """The second runs completely, between two new objects that are written. Every kind of
    step: the first time and the last; one that only reads once. The second runs in this
    process, but the first gets back what it remembered of the packs, as if it were another."""
    module = packing()
    packfile = importlib.import_module("tgit.packfile")
    _, made = built_once("kill", lambda new: kill_repo(new / "r"))

    def copy(name):
        shutil.copytree(made, tmp_path / name / ".tgit")
        return tmp_path / name / ".tgit"

    seen = []
    copy("count")
    with pytest.MonkeyPatch.context() as patch:
        hook_steps(patch, seen.append)
        gc_ok(tgit, tmp_path / "count")
    chosen = set()
    for label in set(seen):
        at = [n for n, other in enumerate(seen) if other == label]
        chosen |= {at[0]} if label in ("size", "read_object", "_total") else {at[0], at[-1]}
    assert {"stream", "_copied", "keep after", "unlink loose", "unlink .pack"} <= set(seen), seen

    for number in sorted(chosen):
        where = f"at step {number}, {seen[number]}"
        repo = copy(str(number))
        truth = contents(repo)
        calls, second = [], []

        def reached(label):
            calls.append(label)
            if len(calls) != number + 1 or second:
                return
            second.append("running")
            some_blobs(repo, 1, b"written between the two")
            truth.update(contents(repo))
            remembered = dict(packfile._known)
            try:
                second[0] = module.gc(repo)
            except Exception as e:  # not through the first one: it is reported below
                second[0] = e
            packfile._known.clear()
            packfile._known.update(remembered)
            some_blobs(repo, 1, b"written after the second gc")
            truth.update(contents(repo))

        with pytest.MonkeyPatch.context() as patch:
            hook_steps(patch, reached)
            code, out, err = tgit(repo.parent, "gc")
        assert second and isinstance(second[0], str), (where, second)
        if "keep after" in seen[: number + 1]:  # the first holds its pack: nothing can stop it
            assert code == 0, (where, err)
        else:
            assert code == 0 or clear_fatal(code, err), (where, code, err)
        for oid, expected in truth.items():  # Git judges once, after the last gc
            assert objects.read_object(repo, oid) == expected, (where, oid)
        assert len(packs(repo)) <= 2, (where, pack_folder(repo))
        assert not [n for n in pack_folder(repo) if n.endswith(".keep")], where
        gc_ok(tgit, repo.parent)
        assert loose(repo) == [] and len(packs(repo)) == 1, where
        check_intact(repo, truth)


def level_one_pack(repo, pack):
    """The objects of `pack`, in its order, compressed another way: under a name that sorts
    first, so that a gc copies these entries and writes other bytes than `pack` has."""
    idx = pack.with_suffix(".idx").read_bytes()
    rows = run_git("show-index", cwd=repo.parent, input=idx).decode().splitlines()
    entries = []
    for row in sorted(rows, key=lambda row: int(row.split()[0])):
        kind, data = objects.read_object(repo, row.split()[1])
        packed = zlib.compress(data, 1)
        entries.append(Entry(row.split()[1], KIND_NUMBERS[kind], data, packed=packed))
    data, rows = build_pack(entries)
    name = pack.parent / f"pack-{'0' * 40}"
    name.with_suffix(".pack").write_bytes(data)
    name.with_suffix(".idx").write_bytes(build_idx(rows, data[-20:]))
    assert data != pack.read_bytes()


def one_pack_and_its_other_shape(scratch, module, after):
    """A repo with one pack P of tgit's and the level-1 pack beside it, such that the
    checksum of the second sorts after (or before) that of P: under checksum names that is
    the order of the two packs, and the objects are picked until it is the wanted one."""
    for attempt in range(40):
        folder = scratch / str(attempt)
        folder.mkdir()
        repo = init(folder)
        for n in range(8):
            blob(repo, b"object %d of try %d, long enough to differ\n" % (n, attempt) * 30)
        truth = contents(repo)
        module.gc(repo)
        (old,) = packs(repo)
        level_one_pack(repo, old)
        other = (old.parent / f"pack-{'0' * 40}.pack").read_bytes()
        if (other[-20:] > old.read_bytes()[-20:]) == after:
            return repo, truth, old
    raise AssertionError("no objects give the wanted order")


@pytest.mark.parametrize("sorts", ["after the old one", "before the old one"])
def test_twice_neither_deletes_the_pack_the_other_needs(scratch, monkeypatch, sorts):
    """A has its pack P1 in place and is about to delete the old P. Then B runs, from P and
    P1, and copies from the one that sorts first. Then A deletes P, and B deletes P1.

    With packs named after their checksum, B's pack can be P (or P1) again, and nothing is
    left. Fresh names are given here in the same order as the checksums have.
    """
    module = packing()
    after = sorts.startswith("after")
    secrets = importlib.import_module("secrets")
    real_names = secrets.token_hex
    given = []  # names for the next packs; when none is left, P's (one for each try)
    monkeypatch.setattr(secrets, "token_hex", lambda size=20: given.pop() if given else "7" * 40)
    repo, truth, old = one_pack_and_its_other_shape(scratch, module, after)
    # A's, and for B any other (the list is read from its end).
    given += [real_names(20), "f" * 40 if after else "0" * 39 + "1"]
    before = {p.name for p in packs(repo)}
    steps, new = [], []
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        file = Path(os.fsdecode(path)).name
        if file == old.name and not steps:  # A is about to delete P
            steps.append("A waits")
            new.extend(p.name for p in packs(repo) if p.name not in before)
            # The .keep of P1 would keep B off it. That is the other guard, with tests of
            # its own: here B looks past it, so that the fresh names alone must do.
            with pytest.MonkeyPatch.context() as blind:
                blind.setattr(module, "_is_kept", lambda path: False)
                module.gc(repo)  # B
            steps.append("B is done")
        elif new and file == new[0] and steps == ["A waits"]:  # B, about to delete P1
            steps.append("A deletes P")
            with contextlib.suppress(FileNotFoundError):
                writable(old)
                real_unlink(old)
        return real_unlink(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "unlink", unlink)
        patch.setattr(os, "remove", unlink)
        module.gc(repo)  # A
    check_intact(repo, truth)
    assert steps == ["A waits", "A deletes P", "B is done"]


class Turns:
    """Threads of which only one runs at a time. At each step it hands over, and the seed
    says who goes on: the same seed gives the same interleaving, without any timing."""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.me = threading.local()
        self.back = threading.Semaphore(0)
        self.threads = {}  # thread -> its semaphore
        self.done = set()

    def step(self):
        turn = getattr(self.me, "turn", None)
        if turn:
            self.back.release()
            assert turn.acquire(timeout=60)

    def hooked(self, real):
        def call(*args, **kwargs):
            self.step()
            return real(*args, **kwargs)

        return call

    def start(self, work):
        turn = threading.Semaphore(0)

        def run():
            self.me.turn = turn
            assert turn.acquire(timeout=60)
            try:
                work()
            finally:
                self.done.add(thread)
                self.back.release()

        thread = threading.Thread(target=run, daemon=True)
        self.threads[thread] = turn
        thread.start()

    def run(self, between):
        """Until all are done; between two steps, sometimes `between()`."""
        waiting = list(self.threads)
        current = self.rng.choice(waiting)
        while waiting:
            # Mostly stay with one, so that another can overtake it by several steps.
            if current not in waiting or self.rng.random() < self.rng.choice((0.05, 0.4)):
                current = self.rng.choice(waiting)
            self.threads[current].release()
            assert self.back.acquire(timeout=60), "a gc hangs"
            waiting = [thread for thread in waiting if thread not in self.done]
            if self.rng.random() < 0.02:
                between()


ROUNDS = 12


def test_rounds_of_three_or_four_gcs_and_a_writer_at_random_steps(scratch, monkeypatch):
    module = packing()
    packfile = importlib.import_module("tgit.packfile")
    secrets = importlib.import_module("secrets")
    repo, written, finished = None, {}, []  # written: name -> content

    def write(data):
        written[blob(repo, data)] = ("blob", data)

    def intact(where):
        for oid, expected in written.items():
            assert objects.has(repo, oid), (where, "has() misses", oid)
            assert objects.read_object(repo, oid) == expected, (where, oid)

    for seed in range(ROUNDS):
        if seed % 4 == 0:  # a new repo now and then: rounds stay short
            if repo:
                check_intact(repo, written) if seed == 4 else intact("before a new repo")
            (scratch / str(seed)).mkdir()
            repo, written = init(scratch / str(seed)), {}
        names = random.Random(-1 - seed)  # the pack names too, so that a seed repeats
        turns = Turns(seed)

        def between():
            number = turns.rng.randrange(1000)
            write(b"by the writer %d %d\n" % (seed, number))
            if turns.rng.random() < 0.5:  # one that is stored already
                write(turns.rng.choice(list(written.values()))[1])

        def one_gc():
            try:
                finished.append(module.gc(repo))
            except (module.TgitError, OSError) as e:  # `fatal:` for the command: allowed
                finished.append(e)
            except BaseException as e:
                finished.append(e)
                failures.append(e)

        failures = []
        for n in range(3):
            write(b"round %d, loose %d\n" % (seed, n) * 3)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(secrets, "token_hex", lambda n=20: names.randbytes(n).hex())
            for target, name in (
                (os, "unlink"), (os, "replace"), (os, "fsync"), (packfile, "_listing"),
                (objects, "read_object"), (module, "stream"), (module, "check"),
                (module, "keep"),
            ):
                patch.setattr(target, name, turns.hooked(getattr(target, name)))
            for _ in range(3 + seed % 2):
                turns.start(one_gc)
            turns.run(between)
        assert failures == [], (seed, failures)
        intact(f"seed {seed}, after {finished[-4:]}")
        module.gc(repo)
        intact(f"seed {seed}, after one more gc")
        assert loose(repo) == [] and len(packs(repo)) == 1, seed
    worked = [line for line in finished if isinstance(line, str) and line.startswith("packed")]
    assert len(worked) >= ROUNDS, finished[-10:]
    check_intact(repo, written)


# Processes for the race. argv: the project folder, the file that says stop, a log of names.
WRITER = r"""
import os, sys, time
from tgit import objects
folder, stop, log = sys.argv[1:4]
repo, n = __import__("pathlib").Path(folder) / ".tgit", 0
with open(log, "a", newline="\n") as f:
    while not os.path.exists(stop):
        data = b"written %d\n" % (n % 700)
        oid = objects.write_object(repo, "blob", data)
        tree = objects.write_object(repo, "tree", objects.tree_content(
            [(b"100644", b"f%d" % (n % 3), oid)]))
        f.write(oid + "\n" + tree + "\n")
        f.flush()
        n += 1
        time.sleep(0.005)
"""
READER = r"""
import os, random, sys
from tgit import objects
folder, stop, log = sys.argv[1:4]
repo, reads = __import__("pathlib").Path(folder) / ".tgit", 0
while not os.path.exists(stop):
    names = open(log).read().split("\n")[:-1]
    for oid in names[-20:] + random.sample(names, min(len(names), 40)):
        assert objects.has(repo, oid), "has() misses " + oid
        objects.read_object(repo, oid)
        reads += 1
print(reads)
"""
LOOPER = r"""
import os, sys, time
from tgit.cli import main
folder, stop, log = sys.argv[1:4]
os.chdir(folder)
while not os.path.exists(stop):
    code = main(["gc"])
    sys.stdout.write("code %d\n" % code)
    sys.stdout.flush()
    time.sleep(0.05)
"""


def test_race_readers_writers_and_two_gc_loops(scratch, tmp_path, tgit):
    packing()
    repo, truth = layout(scratch, "loose+packs")
    stop, log = tmp_path / "stop", tmp_path / "names"
    log.write_bytes("".join(oid + "\n" for oid in truth).encode())
    started = []
    try:
        for number, script in enumerate((WRITER, READER, LOOPER, LOOPER)):
            out = open(tmp_path / f"out{number}", "wb")
            err = open(tmp_path / f"err{number}", "wb")
            process = subprocess.Popen(
                [sys.executable, "-c", script, str(scratch), str(stop), str(log)],
                cwd=scratch, stdout=out, stderr=err,
            )
            started.append((process, out, err))
        begun = time.monotonic()

        def enough():  # five seconds, and longer until both loops together packed three times
            said = (tmp_path / "out2").read_bytes() + (tmp_path / "out3").read_bytes()
            spent = time.monotonic() - begun
            return spent > 20 or (spent > 5 and said.count(b"packed ") >= 3)

        while not enough() and all(p.poll() is None for p, _, _ in started):
            time.sleep(0.1)
        stop.write_bytes(b"")
        codes = [p.wait(timeout=60) for p, _, _ in started]
    finally:
        for process, out, err in started:
            if process.poll() is None:
                process.kill()
                process.wait()
            out.close()
            err.close()
    errors = [(tmp_path / f"err{n}").read_text(errors="replace") for n in range(4)]
    assert codes == [0, 0, 0, 0], errors
    said = (tmp_path / "out2").read_bytes() + (tmp_path / "out3").read_bytes()
    assert set(re.findall(rb"code (\d+)", said)) <= {b"0", b"128"}, errors
    assert "Traceback" not in "".join(errors)
    assert len(re.findall(rb"packed ", said)) >= 3, (said, errors)
    assert int((tmp_path / "out1").read_bytes()) > 0

    written = set(log.read_text().split())
    now = contents(repo)
    assert sorted(written - set(now)) == []
    truth = {oid: now[oid] for oid in written}
    check_intact(repo, truth)
    gc_ok(tgit, scratch)
    check_intact(repo, truth)
    assert loose(repo) == [] and len(packs(repo)) == 1


# --- step 7 and temporary files ------------------------------------------------------


def orphan_of(repo, names):
    """The index (and .rev) that a killed gc leaves: those of a pack of these names."""
    pack = add_pack(repo, names, remove=False)
    writable(pack)
    os.unlink(pack)
    return sorted(pack.parent.glob(pack.stem + ".*"))


def test_leftover_index_with_all_names_in_the_new_pack_is_deleted(scratch, tgit):
    repo, truth = layout(scratch, "loose")
    files = orphan_of(repo, loose(repo)[:3])
    assert {p.suffix for p in files} >= {".idx"}
    gc_ok(tgit, scratch)
    assert [p for p in files if p.exists()] == []
    check_packed(repo, truth)


def test_leftover_index_with_one_name_elsewhere_stays(scratch, tgit):
    repo, truth = layout(scratch, "loose")
    known = loose(repo)[0]
    foreign = whole("blob", b"nowhere in this repo\n")
    pack, rows = build_pack([foreign])
    rows.append((known, 12, 0))
    idx = repo / "objects" / "pack" / f"pack-{'ab' * 20}.idx"
    idx.parent.mkdir(exist_ok=True)
    idx.write_bytes(build_idx(rows, pack[-20:]))
    idx.with_suffix(".rev").write_bytes(b"its rev\n")
    data = idx.read_bytes()
    gc_ok(tgit, scratch)
    assert idx.read_bytes() == data and idx.with_suffix(".rev").exists()
    assert loose(repo) == []
    check_intact(repo, truth)


def test_leftover_index_whose_names_are_only_in_a_kept_pack_stays(scratch, tgit):
    repo = init(scratch)
    names = some_blobs(repo, 4)
    kept = add_pack(repo, names[:2])
    kept.with_suffix(".keep").write_bytes(b"")
    foreign = [(oid, 12, 0) for oid in names[:2]]
    idx = kept.parent / f"pack-{'cd' * 20}.idx"
    idx.write_bytes(build_idx(foreign, b"\0" * 20))
    truth = contents(repo)
    gc_ok(tgit, scratch)
    assert idx.exists()
    check_intact(repo, truth)


@pytest.mark.parametrize("data", [b"", b"junk" * 500, b"\xfftOc\0\0\0\2" + bytes(1100)],
                         ids=["empty", "junk", "wrong-checksum"])
def test_leftover_broken_index_stays_and_is_no_error(scratch, tgit, data):
    repo, truth = layout(scratch, "loose+pack")
    idx = repo / "objects" / "pack" / f"pack-{'ef' * 20}.idx"
    idx.write_bytes(data)
    assert LINE.fullmatch(gc_ok(tgit, scratch))
    assert idx.read_bytes() == data
    assert loose(repo) == [] and len(packs(repo)) == 1
    check_intact(repo, truth)


@pytest.mark.parametrize("work", [True, False], ids=["packing", "nothing-to-pack"])
def test_leftover_temp_files_older_than_a_day_are_deleted(scratch, tgit, work):
    repo, truth = layout(scratch, "loose")
    folder = repo / "objects" / "pack"
    folder.mkdir(exist_ok=True)
    if not work:
        add_pack(repo, loose(repo))
    now = time.time()
    ages = {"old": now - 2 * 86400, "young": now - 3600}
    for how_old, stamp in ages.items():
        for kind in ("pack", "idx"):
            path = folder / f"tmp_{kind}_{how_old}"
            path.write_bytes(b"half")
            os.utime(path, (stamp, stamp))
    os.chmod(folder / "tmp_pack_old", stat.S_IREAD)
    # A .pack without index is never deleted, however old, also not with its old .keep.
    lone = [folder / f"pack-{digit * 40}.pack" for digit in "89"]
    for path in lone:
        path.write_bytes(b"a pack whose index something took")
        age(path, days=400)
    lone[1].with_suffix(".keep").write_bytes(b"held by tgit gc\n")
    age(lone[1].with_suffix(".keep"), days=400)
    assert (gc_ok(tgit, scratch) != NOTHING) == work
    assert temps(repo) == ["tmp_idx_young", "tmp_pack_young"]
    assert all(path.read_bytes() == b"a pack whose index something took" for path in lone)
    assert not lone[1].with_suffix(".keep").exists()
    check_intact(repo, truth)


# --- count-objects -------------------------------------------------------------------


def strays(repo):
    """Every kind of file that is, or is not, garbage."""
    top = repo / "objects"
    folder = top / "pack"
    pack = add_pack(repo, loose(repo)[:4], remove=False)  # loose and packed
    add_pack(repo, loose(repo)[2:6], remove=False)
    for suffix in (".keep", ".bitmap", ".mtimes", ".promisor", ".foo"):
        pack.with_suffix(suffix).write_bytes(b"x")
    for name in (f"pack-{'1' * 40}.idx", f"pack-{'2' * 40}.pack", f"pack-{'3' * 40}.keep",
                 f"pack-{'4' * 40}.rev", "tmp_pack_x", "foo.pack",
                 "multi-pack-index"):  # which alone here is not garbage
        (folder / name).write_bytes(b"not much")
    (folder / "a-folder").mkdir()
    for name in ("stray", "zz/note", "abc/note", "ab/junk", "ab/tmp_obj_x"):
        path = top / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"junk\n")
    (top / "ab" / "folder").mkdir()
    (top / "ab" / "big-junk").write_bytes(b"g" * 5000)


def without_sizes(out):
    """Elsewhere Git counts disk blocks, so sizes aren't compared there."""
    if os.name == "nt":
        return out
    return re.sub(rb"(?m)^(size(-garbage)?: )\d+|\d+(?= kilobytes)", rb"\1?", out)


@pytest.mark.parametrize("kind", ["empty", "no pack folder", "loose", "loose+packs", "packs",
                                  "strays"])
def test_count_objects_prints_what_git_prints(scratch, tgit, kind):
    if kind in ("empty", "no pack folder"):
        repo = init(scratch)
        if kind == "empty":
            (repo / "objects" / "pack").mkdir()
    else:
        repo, _ = layout(scratch, "loose" if kind == "strays" else kind)
        blob(repo, os.urandom(3000))
        if kind == "strays":
            strays(repo)
    before = snapshot(repo)
    for flags in ([], ["-v"]):
        expected = git_in(repo, "count-objects", *flags)
        if kind == "strays" and flags:
            for line in (rb"garbage: [1-9]", rb"size-garbage: [1-9]", rb"prune-packable: [1-9]"):
                assert re.search(rb"(?m)^" + line, expected), expected
        code, out, err = tgit(scratch, "count-objects", *flags)
        assert code == 0, err
        assert without_sizes(out) == without_sizes(expected)
    assert snapshot(repo) == before


def test_count_objects_after_gc(scratch, tgit):
    repo, _ = layout(scratch, "loose+packs")
    gc_ok(tgit, scratch)
    expected = git_in(repo, "count-objects", "-v")
    assert b"count: 0\n" in expected and b"packs: 1\n" in expected
    code, out, _ = tgit(scratch, "count-objects", "-v")
    assert (code, without_sizes(out)) == (0, without_sizes(expected))


# --- verify-pack ---------------------------------------------------------------------


def delta_pack(folder, name="p", options=("--window=10", "--depth=50"), tag=b""):
    """A pack of Git's in `folder`, with chains of several lengths. Its name without suffix."""
    template, full = built_once(
        (name, options, tag), lambda new: build_delta_pack(new, name, options, tag)
    )
    for path in template.glob(full + ".*"):
        shutil.copy2(path, folder / path.name)
    return full


def build_delta_pack(folder, name, options, tag):
    repo = init(folder / f"repo-{name}")
    text = b"".join(b"line %03d of the text %s\n" % (n, tag) for n in range(120))
    lines, names = text.splitlines(keepends=True), []
    for n in range(8):  # each version rewrites its own part and keeps the others: chains
        lines[n * 12 : n * 12 + 12] = [
            b"rewritten in version %d, line number %02d %s\n" % (n, m, tag + b"+" * n)
            for m in range(12)
        ]
        names.append(blob(repo, b"".join(lines)))
    names += [blob(repo, b""), blob(repo, bytes(range(256)))]
    listed = "".join(oid + "\n" for oid in names).encode()
    hashed = git_in(repo, "pack-objects", "-q", *options, str(folder / name), input=listed)
    return f"{name}-{hashed.decode().strip()}"


def compare_verify(tgit, folder, *args):
    """tgit verify-pack and Git's, from the same folder: same stdout and exit code."""
    expected = run_git("verify-pack", *args, cwd=folder, check=False)
    code, out, err = tgit(folder, "verify-pack", *args)
    assert (code, out) == (expected.returncode, expected.stdout), (args, err)
    if code:
        assert err
    return expected


@pytest.mark.parametrize("form", ["{}.pack", "{}.idx", "{}"], ids=["pack", "idx", "neither"])
@pytest.mark.parametrize("flags", [[], ["-v"]], ids=["quiet", "verbose"])
def test_verify_a_pack_of_git(scratch, tgit, form, flags):
    name = delta_pack(scratch)
    expected = compare_verify(tgit, scratch, *flags, form.format(name))
    assert expected.returncode == 0
    if flags:
        assert b"chain length = 2" in expected.stdout, expected.stdout


@pytest.mark.parametrize("kind", ["no deltas", "one object", "no objects", "64-bit positions"])
def test_verify_unusual_packs(scratch, tgit, kind):
    repo = init(scratch / "repo")
    names = {"no objects": [], "one object": some_blobs(repo, 1)}.get(kind)
    if names is None:
        names = some_blobs(repo, 3)
    listed = "".join(oid + "\n" for oid in names).encode()
    hashed = git_in(repo, "pack-objects", "-q", "--window=0", str(scratch / "p"), input=listed)
    name = f"p-{hashed.decode().strip()}"
    if kind == "64-bit positions":
        writable(scratch / f"{name}.idx")
        os.unlink(scratch / f"{name}.idx")
        run_git("index-pack", "--index-version=2,0x10", f"{name}.pack", cwd=scratch)
    assert compare_verify(tgit, scratch, "-v", f"{name}.idx").returncode == 0
    assert compare_verify(tgit, scratch, f"{name}.pack").returncode == 0


def test_verify_the_pack_that_tgit_gc_made(scratch, tgit):
    repo, _ = layout(scratch, "loose+packs")
    gc_ok(tgit, scratch)
    (pack,) = packs(repo)
    relative = pack.relative_to(scratch).as_posix()
    assert compare_verify(tgit, scratch, "-v", relative).returncode == 0
    assert compare_verify(tgit, scratch, str(pack.with_suffix(".idx"))).returncode == 0
    assert compare_verify(tgit, scratch, "-v", str(pack.with_suffix(""))).returncode == 0


def change(path, edit):
    writable(path)
    data = bytearray(path.read_bytes())
    edit(data)
    path.write_bytes(data)


def flip(at):
    def edit(data):
        data[at if at is not None else len(data) // 2] ^= 1

    return edit


def patched_index(edit):
    """Change an index and give it a right checksum again."""

    def whole_file(data):
        body = bytearray(data[:-20])
        edit(body)
        data[:] = checksummed(bytes(body))

    return whole_file


def wrong_crc(body):
    (count,) = struct.unpack_from(">I", body, 8 + 255 * 4)
    body[8 + 1024 + 20 * count] ^= 1


DAMAGE = {
    "a byte of an object": (".pack", flip(None)),
    "the pack checksum": (".pack", flip(-1)),
    "cut pack": (".pack", lambda data: data.__delitem__(slice(len(data) // 2, None))),
    "more after the end": (".pack", lambda data: data.extend(b"more")),
    "not a pack": (".pack", lambda data: data.__setitem__(slice(0, 4), b"JUNK")),
    "the index checksum": (".idx", flip(-1)),
    "a CRC in the index": (".idx", patched_index(wrong_crc)),
    "a name in the index": (".idx", patched_index(flip(8 + 1024 + 19))),
    "cut index": (".idx", lambda data: data.__delitem__(slice(1000, None))),
}


@pytest.mark.parametrize("how", [*DAMAGE, "index of another pack", "no pack", "no index",
                                 "no file at all"])
def test_verify_a_bad_pack(scratch, tgit, how):
    name = delta_pack(scratch)
    if how in DAMAGE:
        suffix, edit = DAMAGE[how]
        change(scratch / (name + suffix), edit)
    elif how == "index of another pack":
        other = delta_pack(scratch, "q", tag=b"other")
        writable(scratch / f"{name}.idx")
        shutil.copyfile(scratch / f"{other}.idx", scratch / f"{name}.idx")
    elif how != "no file at all":
        path = scratch / (name + (".pack" if how == "no pack" else ".idx"))
        writable(path)
        os.unlink(path)
    else:
        name = "nothing-here"
    for args in (["-v", f"{name}.pack"], [f"{name}.idx"]):
        assert compare_verify(tgit, scratch, *args).returncode == 1


@pytest.mark.parametrize("flags", [[], ["-v"]], ids=["quiet", "verbose"])
def test_verify_goes_on_after_a_bad_one(scratch, tgit, flags):
    good = delta_pack(scratch)
    bad = delta_pack(scratch, "q", tag=b"bad")
    change(scratch / f"{bad}.pack", flip(None))
    last = delta_pack(scratch, "r", tag=b"last")
    args = [f"{good}.pack", f"{bad}.idx", "missing.pack", last]
    expected = compare_verify(tgit, scratch, *flags, *args)
    assert expected.returncode == 1
    if flags:
        assert expected.stdout.count(b": ok\n") == 2 and expected.stdout.count(b": bad\n") == 2
