"""M5b part 1: reading a repo that Git has packed (contract m5b.md, sections 1 to 4).

Every repo is packed by real Git, so no loose object is left. A command or a page must then
answer exactly as it did before. `tgit.packfile`, `objects.has`, `size` and `starting_with`
are looked up inside the tests, so that each one fails by itself while they are missing.
"""

import builtins
import hashlib
import importlib
import io
import itertools
import os
import shutil
import stat
import threading
import time

import pytest

import test_packfile as hand
import test_story
import test_transfer
from conftest import run_git
from test_status import put
from test_switch import pinned_env, tgit, work_files  # noqa: F401
from test_web_read import build
from tgit import objects, transfer
from tgit.repo import TgitError, init

pytest_plugins = ["forge_fixtures"]

ABSENT = "1" * 40
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


# --- packing with real Git ------------------------------------------------------


def loose(repo):
    """The names of the loose objects of a .tgit or bare folder."""
    found = (repo / "objects").glob("??/*")
    return sorted(p.parent.name + p.name for p in found if len(p.name) == 38)


def packs(repo):
    return sorted((repo / "objects" / "pack").glob("*.pack"))


def git_in(repo, *args, **kwargs):
    return run_git(f"--git-dir={repo}", *args, cwd=repo.parent, **kwargs)


def pack_all(repo):
    """Everything into a pack, also what no branch reaches; no loose object stays."""
    if not loose(repo):
        return
    git_in(repo, "repack", "-a", "-d", "-k", "-q", input=b"")
    left = loose(repo)
    if left:  # -k does nothing if no ref reaches anything
        (repo / "objects" / "pack").mkdir(exist_ok=True)
        names = "".join(oid + "\n" for oid in left).encode()
        git_in(repo, "pack-objects", "-q", str(repo / "objects" / "pack" / "pack"), input=names)
        git_in(repo, "prune-packed", "-q")
    assert loose(repo) == [] and packs(repo)


def all_objects(repo):
    """{name: (kind, size)} as Git sees them, packed or loose."""
    out = git_in(repo, "cat-file", "--batch-all-objects", "--batch-check")
    rows = (line.split() for line in out.decode().splitlines())
    return {oid: (kind, int(size)) for oid, kind, size in rows}


def entries(pack):
    """{name: (kind, start, length in the pack, is a delta)} from `git verify-pack -v`."""
    out = run_git("verify-pack", "-v", str(pack.with_suffix(".idx")), cwd=pack.parent)
    found = {}
    for line in out.decode().splitlines():
        words = line.split()
        if len(words) in (5, 7) and len(words[0]) == 40:
            found[words[0]] = (words[1], int(words[4]), int(words[3]), len(words) == 7)
    return found


def contents(repo):
    """{name: (kind, content)} of every object, from one `git cat-file --batch`."""
    names = "".join(oid + "\n" for oid in all_objects(repo)).encode()
    out, found = io.BytesIO(git_in(repo, "cat-file", "--batch", input=names)), {}
    while line := out.readline():
        oid, kind, size = line.decode().split()
        found[oid] = (kind, out.read(int(size)))
        out.read(1)  # the newline after the content
    return found


def writable(path):
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)  # Git makes its packs read-only


def packfile():
    return importlib.import_module("tgit.packfile")


# --- a repo with every kind of object, packed partly as deltas ------------------


def numbered(changed):
    return b"".join(b"line %04d %s\n" % (n, b"changed" if n == changed else b"-" * 30)
                    for n in range(200))


def make_history(repo):
    """Blobs, trees and commits that are alike, so that Git deltifies some of each."""
    objects.write_object(repo, "blob", b"")
    objects.write_object(repo, "blob", bytes(range(256)) * 20)
    objects.write_object(repo, "tree", b"")
    parent = None
    for number in range(5):
        files = {b"d/e/file%02d" % n: objects.write_object(repo, "blob", b"%d\n" % n)
                 for n in range(12)}
        files[b"long.txt"] = objects.write_object(repo, "blob", numbered(number * 20))
        files[b"d/e/file00"] = objects.write_object(repo, "blob", b"round %d\n" % number)
        lines = [f"tree {objects.write_tree(repo, files)}"]
        lines += [f"parent {parent}"] if parent else []
        who = f"Ada <ada@example.com> {1700000000 + number} +0000"
        lines += [f"author {who}", f"committer {who}", "", "the same words. " * 60, str(number), ""]
        parent = objects.write_object(repo, "commit", "\n".join(lines).encode())
    (repo / "refs" / "heads" / "main").write_bytes(parent.encode() + b"\n")
    return parent


@pytest.fixture
def repo(scratch):
    return init(scratch)


@pytest.fixture(scope="module", params=["loose", "packed", "both"])
def stored(request, tmp_path_factory):
    """(repo, {name: (kind, content)}): all of it loose, packed, or packed and loose.
    Its tests only read, so one of each is made."""
    repo = init(tmp_path_factory.mktemp(request.param))
    make_history(repo)
    truth = contents(repo)
    saved = repo.parent / "saved"
    shutil.copytree(repo / "objects", saved)
    if request.param != "loose":
        pack_all(repo)
        (pack,) = packs(repo)
        deltas = {kind for kind, _, _, delta in entries(pack).values() if delta}
        assert deltas == {"blob", "tree", "commit"}  # else deltas aren't tested at all
    if request.param == "both":
        shutil.copytree(saved, repo / "objects", dirs_exist_ok=True)
        assert loose(repo) and packs(repo)
    return repo, truth


# --- section 4: the functions of objects.py -------------------------------------


def test_read_object_gives_what_git_gives(stored):
    repo, truth = stored
    for oid, expected in truth.items():
        assert objects.read_object(repo, oid) == expected, oid


def test_has_says_yes_to_every_stored_object(stored):
    repo, truth = stored
    assert all(objects.has(repo, oid) for oid in truth)
    assert not objects.has(repo, ABSENT)


def test_size_gives_kind_and_size_as_git(stored):
    repo, truth = stored
    for oid, (kind, data) in truth.items():
        assert objects.size(repo, oid) == (kind, len(data)), oid


def test_read_blob_and_require_check_the_kind(stored):
    repo, truth = stored
    for oid, (kind, data) in truth.items():
        objects.require(repo, oid, kind)
        if kind == "blob":
            assert objects.read_blob(repo, oid) == data
        else:
            with pytest.raises(TgitError, match=f"is a {kind}"):
                objects.read_blob(repo, oid)


def test_starting_with_lists_each_name_once_sorted(stored):
    repo, truth = stored
    some = sorted(truth)[::7]
    prefixes = {oid[:n] for oid in some for n in (2, 3, 4, 7, 39, 40)} | {"00", "ff", ABSENT}
    for prefix in sorted(prefixes):
        expected = sorted(oid for oid in truth if oid.startswith(prefix))
        assert list(objects.starting_with(repo, prefix)) == expected, prefix


def test_starting_with_joins_loose_and_packed_names(repo):
    for number in range(150):
        objects.write_object(repo, "blob", b"old %d" % number)
    pack_all(repo)
    for number in range(150):
        objects.write_object(repo, "blob", b"new %d" % number)
    truth = sorted(all_objects(repo))
    for prefix in {oid[:2] for oid in truth[::10]}:
        expected = [oid for oid in truth if oid.startswith(prefix)]
        assert list(objects.starting_with(repo, prefix)) == expected, prefix


def test_a_missing_object(stored):
    repo, _ = stored
    assert not objects.has(repo, ABSENT)
    assert list(objects.starting_with(repo, ABSENT)) == []
    calls = (objects.size, objects.read_object, objects.read_blob,
             lambda r, o: objects.require(r, o, "blob"))
    for call in calls:
        with pytest.raises(TgitError, match=ABSENT):
            call(repo, ABSENT)


@pytest.mark.parametrize("name", ["has", "size", "read_object", "read_blob", "require"])
def test_a_name_that_is_not_40_hex_digits_is_refused(repo, name):
    good = objects.write_object(repo, "blob", b"x\n")
    pack_all(repo)
    extra = ("blob",) if name == "require" else ()
    for bad in ("", "abcd", good[:39], good + "0", good.upper(), "g" * 40, "../" + good[3:],
                good[:39] + "\n"):
        with pytest.raises(TgitError, match="not a valid object name"):
            getattr(objects, name)(repo, bad, *extra)


def test_write_object_stores_nothing_for_a_packed_object(repo):
    data = bytes(range(256))
    oid = objects.write_object(repo, "blob", data)
    empty = objects.write_object(repo, "tree", b"")
    pack_all(repo)
    assert objects.write_object(repo, "blob", data) == oid
    assert objects.write_object(repo, "tree", b"") == empty == EMPTY_TREE
    assert loose(repo) == []
    new = objects.write_object(repo, "blob", b"new\n")
    assert loose(repo) == [new]


# --- damage ---------------------------------------------------------------------


@pytest.mark.parametrize("delta", [False, True], ids=["whole", "delta"])
def test_a_damaged_object_in_a_pack_names_the_pack(repo, delta):
    make_history(repo)
    pack_all(repo)
    (pack,) = packs(repo)
    oid, (_, start, length, _) = next(
        (o, e) for o, e in entries(pack).items() if e[0] == "blob" and e[3] == delta and e[2] > 20
    )
    assert objects.has(repo, oid)  # the index is open before the damage
    data = bytearray(pack.read_bytes())
    data[start + length // 2] ^= 0x55
    writable(pack)
    pack.write_bytes(data)
    with pytest.raises(TgitError) as error:
        objects.read_object(repo, oid)
    assert pack.stem in str(error.value)


def test_a_wrong_content_under_a_name_is_a_hash_error(repo):
    """The index is patched so that two names lead to each other's objects."""
    first = objects.write_object(repo, "blob", b"first\n")
    second = objects.write_object(repo, "blob", b"second\n")
    pack_all(repo)
    (pack,) = packs(repo)
    index = pack.with_suffix(".idx")
    data = bytearray(index.read_bytes())
    count, names = 2, 8 + 256 * 4
    for table in (names + count * 20, names + count * 24):  # the CRCs, then the offsets
        a, b = data[table : table + 4], data[table + 4 : table + 8]
        data[table : table + 8] = b + a
    data[-20:] = hashlib.sha1(data[:-20]).digest()
    writable(index)
    index.write_bytes(data)
    for oid in (first, second):
        with pytest.raises(TgitError, match="hash") as error:
            objects.read_object(repo, oid)
        assert pack.stem in str(error.value)


# --- the order of looking -------------------------------------------------------


def test_an_object_packed_after_the_first_read_is_found(repo):
    old = objects.write_object(repo, "blob", b"old\n")
    assert objects.read_object(repo, old) == ("blob", b"old\n")
    new = objects.write_object(repo, "blob", b"new\n")
    pack_all(repo)
    for oid, data in ((old, b"old\n"), (new, b"new\n")):
        assert objects.read_object(repo, oid) == ("blob", data)


def test_a_replaced_pack_is_found(repo):
    old = objects.write_object(repo, "blob", b"old\n")
    pack_all(repo)
    assert objects.read_object(repo, old) == ("blob", b"old\n")
    (before,) = packs(repo)
    new = objects.write_object(repo, "blob", b"new\n")
    pack_all(repo)
    assert not before.exists()
    assert {old, new} <= set(all_objects(repo))
    assert objects.read_object(repo, old) == ("blob", b"old\n")
    assert objects.size(repo, new) == ("blob", 4)
    assert objects.has(repo, old) and objects.has(repo, new)


def prepare_gc(repo, oid):
    """A function that does what a gc does to one loose object: pack in, loose file out."""
    holding = repo.parent / "holding"
    holding.mkdir()
    git_in(repo, "pack-objects", "-q", str(holding / "pack"), input=oid.encode() + b"\n")

    def gc():
        (repo / "objects" / "pack").mkdir(exist_ok=True)
        for file in sorted(holding.iterdir(), key=lambda f: f.suffix == ".idx"):
            os.replace(file, repo / "objects" / "pack" / file.name)
        (repo / "objects" / oid[:2] / oid[2:]).unlink()

    return gc


ASK = {
    "has": (lambda repo, oid: objects.has(repo, oid), True),
    "size": (lambda repo, oid: objects.size(repo, oid), ("blob", 6)),
    "read": (lambda repo, oid: objects.read_object(repo, oid), ("blob", b"moved\n")),
}


@pytest.mark.parametrize("name", ASK)
def test_a_gc_right_after_the_first_look_at_the_packs(repo, monkeypatch, name):
    module = packfile()
    oid = objects.write_object(repo, "blob", b"moved\n")
    gc, real, ran = prepare_gc(repo, oid), module.known, []

    def known(where):
        found = real(where)
        if not ran:
            ran.append(1)
            gc()
        return found

    monkeypatch.setattr(module, "known", known)
    for alias, value in list(vars(objects).items()):
        if value is real:  # imported by name
            monkeypatch.setattr(objects, alias, known)
    call, expected = ASK[name]
    assert call(repo, oid) == expected
    assert ran


@pytest.mark.parametrize("name", ["size", "read"])
def test_a_gc_just_as_the_loose_file_is_opened(repo, monkeypatch, name):
    oid = objects.write_object(repo, "blob", b"moved\n")
    gc, real, ran = prepare_gc(repo, oid), io.open, []
    target = os.path.normcase(repo / "objects" / oid[:2] / oid[2:])

    def opening(file, *args, **kwargs):
        if not ran and not isinstance(file, int) and os.path.normcase(file) == target:
            ran.append(1)
            gc()
        return real(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", opening)
    monkeypatch.setattr(builtins, "open", opening)
    call, expected = ASK[name]
    assert call(repo, oid) == expected
    assert ran, "the loose file was never opened"


def vanishing(monkeypatch, times):
    """Pack.read and Pack.size find their pack gone, `times` times. Returns the calls."""
    module, calls = packfile(), []

    def wrap(real):
        def method(self, oid):
            calls.append(oid)
            if len(calls) <= times:
                raise module.Vanished
            return real(self, oid)

        return method

    for name in ("read", "size"):
        monkeypatch.setattr(module.Pack, name, wrap(getattr(module.Pack, name)))
    return calls


@pytest.mark.parametrize("name", ["size", "read"])
def test_a_pack_that_vanishes_a_few_times_is_looked_for_again(repo, monkeypatch, name):
    oid = objects.write_object(repo, "blob", b"moved\n")
    pack_all(repo)
    calls = vanishing(monkeypatch, 4)
    call, expected = ASK[name]
    assert call(repo, oid) == expected
    assert len(calls) > 4


@pytest.mark.parametrize("name", ["size", "read"])
def test_a_pack_that_always_vanishes_ends_in_a_tgit_error(repo, monkeypatch, name):
    oid = objects.write_object(repo, "blob", b"moved\n")
    pack_all(repo)
    calls = vanishing(monkeypatch, 1000)
    with pytest.raises(TgitError):
        ASK[name][0](repo, oid)
    assert 2 <= len(calls) <= 12  # it gives up


# --- a gc between the listing and the opening -------------------------------------

PRECIOUS = b"precious\n"
PRECIOUS_ID = hand.blob_oid(PRECIOUS)
LOOK_UP = {
    "has": (lambda repo: objects.has(repo, PRECIOUS_ID), True),
    "size": (lambda repo: objects.size(repo, PRECIOUS_ID), ("blob", len(PRECIOUS))),
    "read": (lambda repo: objects.read_object(repo, PRECIOUS_ID), ("blob", PRECIOUS)),
    "starting_with": (lambda repo: list(objects.starting_with(repo, PRECIOUS_ID[:6])),
                      [PRECIOUS_ID]),
}


class Listed(list):
    """What os.scandir gives, read to its end."""

    def __enter__(self):
        return iter(self)

    def __exit__(self, *exc):
        pass


def on_listing(monkeypatch, repo, act):
    """Call act(number) just after each listing of the pack folder, before the reader gets
    it. The listing shows the folder as it was before; names that act returns are left out."""
    folder = os.path.normcase(os.path.abspath(repo / "objects" / "pack"))
    real_scandir, real_listdir, numbers = os.scandir, os.listdir, itertools.count(1)

    def is_it(path):
        return (not isinstance(path, int)
                and os.path.normcase(os.path.abspath(os.fsdecode(path))) == folder)

    def scandir(path="."):
        if not is_it(path):
            return real_scandir(path)
        with real_scandir(path) as found:
            seen = list(found)
        for entry in seen:
            entry.stat()  # cached now, as on Windows
        hidden = act(next(numbers)) or ()
        return Listed(entry for entry in seen if entry.name not in hidden)

    def listdir(path="."):
        if not is_it(path):
            return real_listdir(path)
        seen = real_listdir(path)
        hidden = act(next(numbers)) or ()
        return [name for name in seen if name not in hidden]

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", listdir)


def put_pack(repo, digit, entries_):
    """A pack and its index under the name pack-<digit * 40>, so the order is ours."""
    pack, rows = hand.build_pack(entries_)
    folder = repo / "objects" / "pack"
    folder.mkdir(parents=True, exist_ok=True)
    paths = folder / f"pack-{digit * 40}.pack", folder / f"pack-{digit * 40}.idx"
    paths[0].write_bytes(pack)
    paths[1].write_bytes(hand.build_idx(rows, pack[-20:]))
    return paths


def before_a_gc(folder, orphan):
    """(repo, gc): the object is in pack P1, which the process has not seen yet. gc() puts
    P2 with the same objects in place, under a name before P1's, and then deletes P1."""
    repo = init(folder)
    if orphan:  # left by a gc that was killed
        (repo / "objects" / "pack").mkdir(exist_ok=True)
        (repo / "objects" / "pack" / f"pack-{'0' * 40}.idx").write_bytes(b"left over")
    assert not objects.has(repo, ABSENT)  # it remembers: no packs
    both = [hand.whole("blob", PRECIOUS), hand.whole("blob", b"other\n")]
    old = put_pack(repo, "f", both)

    def gc():
        put_pack(repo, "1", both[::-1])
        for path in old:
            path.unlink()

    return repo, gc


@pytest.mark.parametrize("orphan", [False, True], ids=["clean", "leftover-idx"])
@pytest.mark.parametrize("name", LOOK_UP)
def test_a_gc_between_a_listing_and_the_opening_loses_nothing(
    tmp_path, monkeypatch, name, orphan
):
    call, expected = LOOK_UP[name]
    # The gc comes after the 1st listing, then after the 2nd, ... as far as there are any.
    for moment in range(1, 30):
        repo, gc = before_a_gc(tmp_path / str(moment), orphan)
        ran = []

        def act(number):
            if number == moment:
                ran.append(1)
                gc()

        with monkeypatch.context() as patch:
            on_listing(patch, repo, act)
            assert call(repo) == expected, f"gc after listing {moment}"
        if not ran:
            break
    assert moment > 1, "the pack folder was never listed: the hook does not work"


@pytest.mark.parametrize("name", LOOK_UP)
def test_a_listing_that_misses_both_packs_is_not_believed(tmp_path, monkeypatch, name):
    repo, gc = before_a_gc(tmp_path / "r", orphan=False)
    ran = []

    def act(number):
        if number == 1:  # the old pack is gone, the new one is not in the listing
            ran.append(1)
            gc()
            return {f"pack-{digit * 40}{end}" for digit in "1f" for end in (".pack", ".idx")}

    on_listing(monkeypatch, repo, act)
    call, expected = LOOK_UP[name]
    assert call(repo) == expected
    assert ran


@pytest.mark.parametrize("name", LOOK_UP)
def test_one_gc_that_deletes_many_packs_does_not_look_like_endless_change(
    repo, monkeypatch, name
):
    assert not objects.has(repo, ABSENT)  # it remembers: no packs
    precious = hand.whole("blob", PRECIOUS)
    old = [hand.made(repo, [precious])]
    old += [hand.made(repo, [hand.whole("blob", b"old %d\n" % n)]) for n in range(24)]
    hand.made(repo, [precious, hand.whole("blob", b"new\n")])  # the gc's pack is there
    assert len(old) > 2 * packfile().LISTINGS
    deleted = []

    def act(number):  # one more old pack goes after each listing
        if old:
            deleted.append(number)
            for path in old.pop(0):
                path.unlink()

    on_listing(monkeypatch, repo, act)
    call, expected = LOOK_UP[name]
    assert call(repo) == expected
    assert deleted


STAYS = b"stays\n"


@pytest.mark.parametrize("missed", [False, True], ids=["new-pack-listed", "new-pack-missed"])
@pytest.mark.parametrize("data", [PRECIOUS, STAYS], ids=["moved", "stays"])
@pytest.mark.parametrize("name", ["has", "size", "read_object", "starting_with"])
def test_an_old_pack_that_is_gone_when_it_is_opened_is_left_out(
    repo, monkeypatch, name, data, missed
):
    assert not objects.has(repo, ABSENT)  # it remembers: no packs
    precious = hand.whole("blob", PRECIOUS)
    hand.made(repo, [hand.whole("blob", STAYS)])
    old = hand.made(repo, [precious])
    new = hand.made(repo, [precious, hand.whole("blob", b"new\n")])
    ran = []

    def act(number):
        if number == 1:  # after the listing, before the old pack is opened
            ran.append(1)
            for path in old:
                path.unlink()
            if missed:  # the new pack shows only from the second listing on
                return {path.name for path in new}

    on_listing(monkeypatch, repo, act)
    oid = hand.blob_oid(data)
    wanted = oid[:6] if name == "starting_with" else oid
    expected = {"has": True, "size": ("blob", len(data)), "read_object": ("blob", data),
                "starting_with": [oid]}[name]
    got = getattr(objects, name)(repo, wanted)
    assert (list(got) if name == "starting_with" else got) == expected
    assert ran


@pytest.mark.parametrize("name", ["has", "size", "read_object", "starting_with"])
def test_a_folder_that_keeps_changing_is_an_error_not_an_answer(repo, monkeypatch, name):
    (repo / "objects" / "pack").mkdir(exist_ok=True)

    def act(number):
        assert number < 200, "it never gives up"
        (repo / "objects" / "pack" / f"pack-{number:040x}.idx").write_bytes(b"new every time")

    on_listing(monkeypatch, repo, act)
    wanted = ABSENT[:6] if name == "starting_with" else ABSENT
    with pytest.raises(TgitError, match="keeps changing"):
        hand.within(30, lambda: getattr(objects, name)(repo, wanted))


def test_a_leftover_index_alone_is_no_error(repo):
    (repo / "objects" / "pack").mkdir(exist_ok=True)
    (repo / "objects" / "pack" / f"pack-{'0' * 40}.idx").write_bytes(b"left over")
    assert not objects.has(repo, ABSENT)
    assert list(objects.starting_with(repo, ABSENT)) == []
    for call in (objects.read_object, objects.size):
        with pytest.raises(TgitError, match="not found"):
            call(repo, ABSENT)


def test_has_forgets_a_pack_that_was_deleted_and_write_object_stores_anew(repo):
    paths = put_pack(repo, "1", [hand.whole("blob", PRECIOUS)])
    assert objects.has(repo, PRECIOUS_ID)  # the index is in memory now
    for path in paths:
        path.unlink()
    assert not objects.has(repo, PRECIOUS_ID)
    assert objects.write_object(repo, "blob", PRECIOUS) == PRECIOUS_ID
    assert loose(repo) == [PRECIOUS_ID]
    assert objects.read_object(repo, PRECIOUS_ID) == ("blob", PRECIOUS)


def test_starting_with_sees_a_pack_added_after_the_first_call(repo):
    assert list(objects.starting_with(repo, PRECIOUS_ID[:6])) == []
    assert not objects.has(repo, ABSENT)
    put_pack(repo, "1", [hand.whole("blob", PRECIOUS)])
    assert list(objects.starting_with(repo, PRECIOUS_ID[:6])) == [PRECIOUS_ID]


# --- odd things in objects/ -----------------------------------------------------


def test_objects_pack_that_is_a_file_means_no_packs(repo):
    oid = objects.write_object(repo, "blob", PRECIOUS)
    folder = repo / "objects" / "pack"
    if folder.is_dir():
        folder.rmdir()
    folder.write_bytes(b"not a folder")
    for name, (call, expected) in LOOK_UP.items():
        assert call(repo) == expected, name
    assert not objects.has(repo, ABSENT)
    with pytest.raises(TgitError, match="not found"):
        objects.read_object(repo, ABSENT)
    assert loose(repo) == [oid]


def test_a_file_where_a_folder_of_loose_objects_belongs(repo):
    put_pack(repo, "1", [hand.whole("blob", PRECIOUS)])
    (repo / "objects" / PRECIOUS_ID[:2]).write_bytes(b"not a folder")
    for name, (call, expected) in LOOK_UP.items():
        assert call(repo) == expected, name
    absent = PRECIOUS_ID[:2] + "0" * 38
    assert not objects.has(repo, absent)
    assert list(objects.starting_with(repo, absent[:8])) == []
    for call in (objects.read_object, objects.size):
        with pytest.raises(TgitError, match="not found"):
            call(repo, absent)


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "with-a-pack-file"])
def test_a_folder_named_like_an_index_is_not_an_index(repo, beside):
    loose_one = objects.write_object(repo, "blob", b"loose\n")
    put_pack(repo, "1", [hand.whole("blob", PRECIOUS)])
    (repo / "objects" / "pack" / f"pack-{'0' * 40}.idx").mkdir()
    if beside:
        (repo / "objects" / "pack" / f"pack-{'0' * 40}.pack").write_bytes(b"junk")

    def check():
        for name, (call, expected) in LOOK_UP.items():
            assert call(repo) == expected, name
        assert objects.read_object(repo, loose_one) == ("blob", b"loose\n")
        assert not objects.has(repo, ABSENT)

    hand.within(30, check)


# --- receiving into a packed repo -----------------------------------------------


def sent_from(source, oids):
    return test_transfer.packed_from(source, oids)


def damaged_entry(damage, oid):
    """An entry under the name of a blob that does not give that blob."""
    entry = hand.Entry(oid, hand.BLOB, PRECIOUS)
    if damage == "other-content":
        entry.data = b"something\n"
    elif damage == "not-zlib":
        entry.packed = b"junk, not zlib"
    else:
        entry.size = len(PRECIOUS) + 1
    return entry


@pytest.mark.parametrize("sent", [True, False], ids=["sent-again", "built-upon"])
@pytest.mark.parametrize("damage", ["other-content", "not-zlib", "wrong-size"])
def test_receive_refuses_to_rest_on_a_damaged_packed_copy(tmp_path, damage, sent):
    source, target = init(tmp_path / "s"), init(tmp_path / "t")
    tip = test_transfer.snap(source, {b"a": PRECIOUS})
    oids = list(transfer.missing(source, [tip], []))
    data = sent_from(source, [oid for oid in oids if sent or oid != PRECIOUS_ID])
    put_pack(target, "1", [damaged_entry(damage, PRECIOUS_ID)])
    assert objects.has(target, PRECIOUS_ID)
    test_transfer.refused(target, data, [tip], error=TgitError)


def test_receive_does_not_count_packed_objects_as_new(tmp_path):
    source, target = init(tmp_path / "s"), init(tmp_path / "t")
    old_files = {b"a": b"one\n", b"d/b": b"two\n"}
    old = test_transfer.snap(source, old_files)
    new = test_transfer.snap(source, {**old_files, b"d/b": b"three\n"}, old)
    assert test_transfer.snap(target, old_files) == old
    (target / "refs" / "heads" / "main").write_bytes(old.encode() + b"\n")
    pack_all(target)
    expected = sorted(set(all_objects(source)) - set(all_objects(target)))
    data = sent_from(source, transfer.missing(source, [new], []))  # everything, old too
    assert test_transfer.receive(target, data, [new]) == len(expected) > 0
    assert loose(target) == expected
    assert test_transfer.receive(target, data, [new]) == 0


def test_many_readers_while_git_repacks(repo):
    make_history(repo)
    truth = contents(repo)
    names = sorted(truth)
    stop, errors, repacks = threading.Event(), [], []
    reads = [0] * 6

    def reader(number):
        try:
            for oid in itertools.cycle(names[number * 11 :] + names[: number * 11]):
                if stop.is_set():
                    return
                assert objects.read_object(repo, oid) == truth[oid], oid
                assert objects.has(repo, oid), oid
                assert objects.size(repo, oid) == (truth[oid][0], len(truth[oid][1])), oid
                reads[number] += 1
        except BaseException as e:  # a thread's failure would otherwise be lost
            errors.append(repr(e))
            stop.set()

    readers = [threading.Thread(target=reader, args=(n,)) for n in range(6)]
    for thread in readers:
        thread.start()
    # On Windows a repack can end with 128, "Permission denied", while a reader has the
    # old pack open. So: repack until enough have succeeded, not for a fixed time.
    good = []  # the number of reads done at each repack that succeeded
    try:
        deadline = time.monotonic() + 90
        while not (all(reads) or stop.is_set() or time.monotonic() > deadline):
            time.sleep(0.01)
        for round_ in itertools.count():
            if stop.is_set() or len(good) >= 4 or time.monotonic() > deadline:
                break
            objects.write_object(repo, "blob", b"round %d\n" % round_)  # a new pack name
            done = git_in(repo, "repack", "-a", "-d", "-k", "-q", input=b"", check=False)
            repacks.append((done.returncode, done.stderr))
            if done.returncode == 0:
                good.append(sum(reads))
    finally:
        stop.set()
        for thread in readers:
            thread.join(20)
    assert set(truth) <= set(all_objects(repo))  # Git lost none, so a miss is ours
    assert errors == []
    assert len(good) >= 4, repacks[-3:]
    assert good[-1] > good[0]  # they were reading in between


# --- the commands on a packed repo ----------------------------------------------


BASE = {
    "long.txt": numbered(-1),
    "d/e/deep": b"deep\n",
    "empty": b"",
    "bin": bytes(range(256)) * 8,
    "same": b"same\n",
}


@pytest.fixture
def twins(tgit, scratch, tmp_path):
    """(plain, packed): two copies of one history with three branches; the second is packed."""
    plain = scratch

    def run(*args):
        code, out, err = tgit(plain, *args)
        assert code == 0, (args, err)

    def commit(files, message):
        for name, data in files.items():
            put(plain, name, data)
        run("add", ".")
        run("commit", "-m", message)

    run("init")
    commit(BASE, "base")
    run("branch", "feature")
    run("branch", "clash")
    commit({"long.txt": numbered(10)}, "main changes line 10")
    run("switch", "feature")
    commit({"long.txt": numbered(150), "new": b"new\n"}, "feature changes line 150")
    run("switch", "clash")
    commit({"long.txt": numbered(10).replace(b"changed", b"clashed")}, "clash on line 10")
    run("switch", "main")
    packed = tmp_path / "packed"
    shutil.copytree(plain, packed)
    pack_all(packed / ".tgit")
    return plain, packed


def rev(folder, name):
    return git_in(folder / ".tgit", "rev-parse", name).decode().strip()


def compare(tgit, twins, steps):
    """Run each step in both copies: (args, exit code) or a function of the folder."""
    plain, packed = twins
    for step in steps:
        if callable(step):
            step(plain)
            step(packed)
            continue
        args, code = step
        before = tgit(plain, *args)
        assert before[0] == code, (args, before)  # the "before packing" half
        assert tgit(packed, *args) == before, args
    assert work_files(plain) == work_files(packed)


def test_reading_commands_answer_the_same_when_packed(tgit, twins):
    plain, _ = twins
    head, side = rev(plain, "main"), rev(plain, "feature")
    tree, blob = rev(plain, "main^{tree}"), rev(plain, "main:long.txt")
    steps = [(args, 0) for args in (
        ("log",), ("log", "--oneline"), ("log", "--graph", "--all"),
        ("log", "--graph", "--all", "--oneline"), ("status",), ("status", "--porcelain"),
        ("diff",), ("diff", "--staged"), ("diff", side, head), ("diff", side[:4], head[:7]),
        ("log", side[:5]), ("log", side), ("branch",), ("merge-base", head[:6], "feature"),
        ("ls-files", "-s"),
        *[("cat-file", how, oid) for how in ("-t", "-s", "-p") for oid in (head, tree, blob)],
    )]
    steps += [(("cat-file", "-p", ABSENT), 128), (("log", ABSENT[:8]), 128)]
    compare(tgit, twins, [
        lambda folder: put(folder, "d/e/deep", b"changed, not staged\n"),
        lambda folder: put(folder, "untracked", b"u\n"),
        *steps,
    ])


def test_writing_commands_work_on_a_packed_repo(tgit, twins):
    plain, packed = twins
    base = rev(plain, "main~1")
    resolved = numbered(10).replace(b"changed", b"both")
    compare(tgit, twins, [
        lambda f: put(f, "more", b"more\n"),
        lambda f: put(f, "copy", BASE["same"]),  # its blob is packed already
        (("add", "."), 0), (("status",), 0), (("diff", "--staged"), 0),
        (("commit", "-m", "more"), 0),
        (("branch", "other", base[:8]), 0),
        (("switch", "other"), 0), (("log", "--oneline"), 0), (("switch", "main"), 0),
        (("merge", "feature"), 0), (("log", "--graph", "--all", "--oneline"), 0),
        (("merge", "clash"), 1), (("status",), 0), (("diff",), 0),
        (("merge", "--abort"), 0),
        (("merge", "clash"), 1),
        lambda f: put(f, "long.txt", resolved),
        (("add", "long.txt"), 0), (("commit", "--no-edit"), 0), (("log", "--graph"), 0),
        (("reset", "--hard", base[:7]), 0), (("status",), 0), (("log",), 0),
        (("switch", "-c", "new-one"), 0), (("branch",), 0),
    ])
    assert loose(packed / ".tgit")  # the new objects
    assert rev(packed, "main") == base
    git_in(packed / ".tgit", "fsck", "--full")


def test_a_short_hash_of_a_loose_and_a_packed_object_is_ambiguous(tgit, twins):
    head = rev(twins[0], "main")
    other = next(
        data for data in (b"%d\n" % n for n in itertools.count())
        if objects.hash_object("blob", data).startswith(head[:4])
    )
    compare(tgit, twins, [
        (("log", head[:4]), 0),
        lambda folder: objects.write_object(folder / ".tgit", "blob", other) and None,
        (("log", head[:4]), 128),
        (("log", head), 0),
    ])
    assert b"ambiguous" in tgit(twins[1], "log", head[:4])[2]


def test_an_object_that_is_loose_and_packed_is_not_ambiguous(tgit, twins):
    plain, packed = twins
    head = rev(plain, "main")
    shutil.copytree(plain / ".tgit" / "objects", packed / ".tgit" / "objects", dirs_exist_ok=True)
    assert head in loose(packed / ".tgit") and packs(packed / ".tgit")
    compare(tgit, twins, [(("log", head[:4]), 0), (("log", "--oneline"), 0)])


# --- the web --------------------------------------------------------------------


def web_read():
    return importlib.import_module("forge.web_read")


@pytest.fixture
def bare(tmp_path):
    """A bare repo with a commit that no branch reaches, then packed."""
    folder, commits = build(
        tmp_path / "bare",
        [("a", "", {b"d/f": numbered(1), b"empty": b""}),
         ("b", "a", {b"d/f": numbered(2), b"empty": b"", b"bin": bytes(range(256))})],
        {"main": "b"},
    )
    tree = run_git("rev-parse", "main^{tree}", cwd=folder).decode().strip()
    lost = run_git("commit-tree", tree, "-m", "lost", cwd=folder).decode().strip()
    truth = all_objects(folder)
    pack_all(folder)
    return folder, commits, lost, truth


def test_reaches_on_a_packed_repo(bare):
    folder, commits, lost, truth = bare
    module = web_read()
    for oid in commits.values():
        assert module.reaches(folder, oid), oid
    blob = next(oid for oid, (kind, _) in truth.items() if kind == "blob")
    for oid in (lost, blob, ABSENT, "abc", "../" * 14):
        assert not module.reaches(folder, oid), oid


def test_blob_size_on_a_packed_repo(bare):
    folder, commits, _, truth = bare
    module = web_read()
    for oid, (kind, size) in truth.items():
        if kind == "blob":
            assert module.blob_size(folder, oid) == size, oid
    for oid in (commits["a"], EMPTY_TREE, ABSENT, "abc"):
        with pytest.raises(TgitError):
            module.blob_size(folder, oid)


def test_pages_of_a_packed_server_repo_are_the_same(site, make_shop):
    shop = make_shop(site)
    files = {"src/a.txt": numbered(1), "empty": b"", "bin": bytes(range(256))}
    first = shop.commit(files)
    second = shop.commit({**files, "src/a.txt": numbered(2)}, first, message="second")
    assert shop.push(first).status == 200
    assert shop.push(second, old=first).status == 200

    def page(path):
        reply = site.request("GET", "/ada/shop" + path, headers={"Cookie": f"tinyforge={shop.ada}"})
        assert reply.status == 200, (path, reply.status, reply.body[:600])
        return reply.body

    paths = ["", "?path=src", "?path=src%2Fa.txt", "?path=bin", "?path=empty", f"?at={first}",
             "/history", "/history?all=1", f"/commits/{first}", f"/commits/{second}"]
    before = {path: page(path) for path in paths}
    assert {path: page(path) for path in paths} == before  # nothing in a page varies
    pack_all(shop.folder)
    for path in paths:
        assert page(path) == before[path], path


# --- fetch, clone and push ------------------------------------------------------


def test_fetch_clone_and_push_with_packed_repos(server, tmp_path):
    """One history, first with the clients packed, then the server, then both."""
    forge, first, (ada, bob, cleo) = test_story.start(
        server, tmp_path, {"bob": "write", "cleo": "read"}
    )
    bob.clone()

    def pack(*people, server_too=False):
        for person in people:
            pack_all(person.work / ".tgit")
        if server_too:
            pack_all(forge.folder())

    # the client is packed: the objects to send, and those they build on
    second = ada.commit(test_story.WITH_A, "second")
    ada.tgit("switch", "-c", "side")
    side = ada.commit(test_story.WITH_AB, "side")
    pack(ada)
    ada.tgit("push", "-u", "origin", "side")
    ada.tgit("switch", "main")
    ada.tgit("push")
    assert forge.branches() == {"main": second, "side": side}

    # only the server is packed: it sends from the pack, and builds on it
    pack(server_too=True)
    bob.tgit("pull")
    assert bob.rev("HEAD") == second
    assert bob.read() == test_story.WITH_A
    assert bob.rev("refs/remotes/origin/side") == side
    third = bob.commit(test_story.WITH_C, "third")
    bob.tgit("push")

    # both are packed: fetch into a packed history, push from one, clone from one
    pack(ada, bob, server_too=True)
    ada.tgit("pull")
    assert ada.rev("HEAD") == third
    fourth = ada.commit(test_story.FINAL, "fourth")
    pack(ada, server_too=True)
    ada.tgit("push")
    cleo.clone()
    assert cleo.rev("HEAD") == fourth
    assert cleo.read() == test_story.FINAL

    assert forge.branches() == {"main": fourth, "side": side}
    for repo_git in (forge.git, ada.git, bob.git, cleo.git):
        repo_git("fsck", "--full")


def test_the_story_with_everything_packed_between_the_steps(
    server, pushes, tmp_path, monkeypatch
):
    real = test_story.Person.tgit

    def tgit_then_pack(person, *args, **kwargs):
        result = real(person, *args, **kwargs)
        if args[0] in ("commit", "merge", "pull", "push"):  # there are new objects
            pack_all(person.work / ".tgit")
        if args[0] == "push":
            for repo in (server.root / "repos").glob("*"):
                pack_all(repo)
        return result

    monkeypatch.setattr(test_story.Person, "tgit", tgit_then_pack)
    test_story.test_three_people_three_stories_one_file(server, pushes, tmp_path)
    assert list(tmp_path.glob("data/repos/*/objects/pack/*.pack"))
