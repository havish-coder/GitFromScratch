"""M5: `tgit.transfer`, the object stream between two repos (contract m5.md, sections 1 and 2).

`missing` is checked against `git rev-list --objects`, received repos against `git fsck`.
Whatever `receive` refuses, it leaves every file of the receiver as it was.
"""

import hashlib
import inspect
import io
import os
import random
import re
import subprocess
import sys
import time
import tracemalloc
import zlib

import pytest

from tgit import objects, transfer
from tgit.repo import TgitError, init

MAGIC = b"TGITOBJ1\n"
ABSENT = "1" * 40
EMPTY_BLOB = objects.hash_object("blob", b"")
EMPTY_TREE = objects.hash_object("tree", b"")


# --- making objects and streams -------------------------------------------------


def commit_bytes(tree, *parents, message="m", when=1700000000):
    who = f"Ada <ada@example.com> {when} +0000"
    lines = [f"tree {tree}", *[f"parent {p}" for p in parents]]
    return "\n".join([*lines, f"author {who}", f"committer {who}", "", message, ""]).encode()


def blob(repo, data):
    return objects.write_object(repo, "blob", data)


def tree(repo, *entries):
    """Entries are (mode, name, hash), mode and name as bytes."""
    return objects.write_object(repo, "tree", objects.tree_content(entries))


def commit(repo, root, *parents, **kwargs):
    return objects.write_object(repo, "commit", commit_bytes(root, *parents, **kwargs))


def snap(repo, files, *parents, **kwargs):
    """A commit of {path: content}."""
    stored = {path: blob(repo, data) for path, data in files.items()}
    return commit(repo, objects.write_tree(repo, stored), *parents, **kwargs)


def raw(kind, data):
    return b"%s %d\x00%s" % (kind.encode(), len(data), data)


def packed(whole):
    """(name, zlib data) of header and content given as they are, right or wrong."""
    return hashlib.sha1(whole).hexdigest(), zlib.compress(whole)


def obj(kind, data):
    return packed(raw(kind, data))


def record(oid, data):
    return bytes.fromhex(oid) + len(data).to_bytes(4, "big") + data


def stream(records, count=None):
    count = len(records) if count is None else count
    body = b"".join(record(*r) for r in records)
    return MAGIC + body + bytes(20) + count.to_bytes(4, "big")


def records_of(data):
    """The records of a well formed stream."""
    found, at = [], len(MAGIC)
    while data[at : at + 20] != bytes(20):
        size = int.from_bytes(data[at + 20 : at + 24], "big")
        found.append((data[at : at + 20].hex(), data[at + 24 : at + 24 + size]))
        at += 24 + size
    return found


# --- looking at repos ------------------------------------------------------------


def loose(repo, oid):
    return repo / "objects" / oid[:2] / oid[2:]


def stored(repo):
    return {p.parent.name + p.name for p in (repo / "objects").glob("??/*")}


def files_of(repo):
    """Everything under .tgit, folders included, so a stray temp file or folder shows."""
    return {
        p.relative_to(repo).as_posix(): p.read_bytes() if p.is_file() else None
        for p in repo.rglob("*")
    }


def named(repo, oid):
    """The hashes an object names."""
    kind, data = objects.read_object(repo, oid)
    if kind == "tree":
        return [entry[2] for entry in objects.parse_tree(data)]
    if kind == "commit":
        header = data.partition(b"\n\n")[0].decode()
        return re.findall("^(?:tree|parent) ([0-9a-f]{40})$", header, re.M)
    return []


def check_order(repo, oids):
    """No duplicates, and nothing comes before an object it names."""
    assert len(set(oids)) == len(oids)
    place = {oid: n for n, oid in enumerate(oids)}
    for n, oid in enumerate(oids):
        for other in named(repo, oid):
            assert place.get(other, -1) < n, f"{other} comes after {oid}, which names it"


def rev_list(git, repo, tips):
    """Real Git's set of all objects the commits `tips` reach."""
    if not tips:
        return set()
    told = git("--git-dir", str(repo), "rev-list", "--objects", *tips, cwd=repo.parent)
    return {line.split()[0] for line in told.decode().splitlines()}


def limits_of(stream=None, object=None, total=None, count=None):
    """Bytes read, bytes of one object, bytes of all objects, records. None: no limit."""
    return transfer.Limits(stream=stream, object=object, total=total, count=count)


def receive(repo, data, wants, tips=(), limits=None):
    limits = limits or limits_of()
    return transfer.receive(repo, io.BytesIO(data), list(wants), list(tips), limits)


def refused(repo, data, wants, tips=(), limits=None, error=None):
    before = files_of(repo)
    with pytest.raises(error or transfer.BadStream):
        receive(repo, data, wants, tips, limits)
    assert files_of(repo) == before


def packed_from(repo, oids):
    return b"".join(transfer.pack(repo, oids))


@pytest.fixture
def new_repo(tmp_path):
    def make(name):
        return init(tmp_path / name)

    return make


# --- missing and reachable, against real Git --------------------------------------


def random_history(repo, seed, size=22):
    """Commits with merges, reverted files, renamed folders and one subtree under two names."""
    rng = random.Random(seed)
    contents = [b"", b"\x00\xff\r\n binary", *[b"text %d\n" % n for n in range(6)]]
    states, names = [], []
    for number in range(size):
        parents = rng.sample(range(number), min(number, rng.choice([1, 1, 1, 2])))
        if number == size // 2:
            parents = []  # a second root
        files = {}
        for p in parents:
            files.update(states[p])
        step = rng.choice(["edit", "edit", "revert", "rename", "copy", "delete", "none"])
        folders = sorted({path.rpartition(b"/")[0] for path in files if b"/" in path})
        if step == "revert" and states:
            files = dict(rng.choice(states))
        elif step in ("rename", "copy") and folders:
            old, new = rng.choice(folders), b"f%d" % number
            for path in [p for p in files if p.startswith(old + b"/")]:
                files[new + path[len(old) :]] = files[path]
                if step == "rename":
                    del files[path]
        elif step == "delete" and files:
            del files[rng.choice(sorted(files))]
        if step == "edit" or not files:
            folder = rng.choice([b"", b"d/", b"d/e/", b"g/"])
            files[folder + rng.choice([b"a", b"b", b"c"])] = rng.choice(contents)
        states.append(files)
        names.append(snap(repo, files, *[names[p] for p in parents], message=f"c{number}"))
    return names, rng


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_missing_is_the_difference_of_two_git_rev_lists(seed, new_repo, git):
    repo = new_repo("a")
    names, rng = random_history(repo, seed)
    cases = [([names[-1]], []), ([names[-1]], [names[-1]])]
    for _ in range(8):
        cases.append((rng.sample(names, rng.randint(1, 3)), rng.sample(names, rng.randint(0, 3))))
    for wants, haves in cases:
        got = transfer.missing(repo, wants, haves)
        assert set(got) == rev_list(git, repo, wants) - rev_list(git, repo, haves), (wants, haves)
        check_order(repo, got)


def test_reachable_gives_the_kinds_git_gives(new_repo, git):
    repo = new_repo("a")
    names, _ = random_history(repo, 4)
    tips = [names[-1], names[-5]]
    listed = "".join(f"{oid}\n" for oid in rev_list(git, repo, tips)).encode()
    told = git("--git-dir", str(repo), "cat-file", "--batch-check", cwd=repo.parent, input=listed)
    expected = dict(line.split()[:2] for line in told.decode().splitlines())
    assert transfer.reachable(repo, tips) == expected


def test_missing_ignores_haves_that_are_no_stored_commit(new_repo, git):
    repo = new_repo("a")
    tip = snap(repo, {b"d/f": b"x\n"}, snap(repo, {b"d/f": b"w\n"}))
    root = named(repo, tip)[0]
    haves = [ABSENT, blob(repo, b"x\n"), root, "nope", "../x", ""]
    got = transfer.missing(repo, [tip], haves)
    assert set(got) == rev_list(git, repo, [tip])
    check_order(repo, got)


@pytest.mark.parametrize("bad", ["absent", "blob", "gapped"])
def test_missing_still_counts_a_good_have_after_a_bad_one(bad, new_repo, git):
    repo = new_repo("a")
    old = snap(repo, {b"f": b"old\n"}, message="old")
    want = snap(repo, {b"f": b"new\n"}, old, message="want")
    lost = snap(repo, {b"g": b"lost\n"}, message="lost")
    gapped = snap(repo, {b"g": b"over the gap\n"}, lost, message="gapped")
    loose(repo, lost).unlink()
    first = {"absent": ABSENT, "blob": blob(repo, b"old\n"), "gapped": gapped}[bad]
    got = transfer.missing(repo, [want], [first, old])
    assert set(got) == rev_list(git, repo, [want]) - rev_list(git, repo, [old])


@pytest.mark.parametrize("want", [ABSENT, "blob", "tree", "nope", "../x"])
def test_missing_refuses_a_want_that_is_no_stored_commit(want, new_repo):
    repo = new_repo("a")
    tip = snap(repo, {b"f": b"x\n"})
    want = {"blob": blob(repo, b"x\n"), "tree": named(repo, tip)[0]}.get(want, want)
    with pytest.raises(TgitError):
        transfer.missing(repo, [tip, want], [])


@pytest.mark.parametrize("gap", ["parent", "tree", "blob"])
def test_missing_copes_with_a_gap_below_a_have(gap, new_repo, git):
    repo = new_repo("a")
    base = snap(repo, {b"shared": b"s\n"})
    old = snap(repo, {b"shared": b"s\n", b"d/only": b"only old\n"}, base, message="old")
    have = snap(repo, {b"shared": b"s\n", b"d/only": b"newer\n"}, old, message="have")
    want = snap(repo, {b"shared": b"s\n", b"mine": b"m\n"}, base, message="want")
    everything = rev_list(git, repo, [want])
    exact = everything - rev_list(git, repo, [have])
    lost = {"parent": old, "tree": named(repo, old)[0], "blob": blob(repo, b"only old\n")}[gap]
    loose(repo, lost).unlink()
    got = transfer.missing(repo, [want], [have])
    assert exact <= set(got) <= everything
    check_order(repo, got)


# --- pack, then receive -----------------------------------------------------------


@pytest.fixture
def sender(new_repo, git):
    """(repo, old tip, tip, hashes of the objects that real Git wrote)."""
    repo = new_repo("sender")
    old = snap(repo, {b"a": b"one\n", b"d/e/f": bytes(range(256)), b"empty": b""})
    text = b"a line of text\n" * 200
    told = git("--git-dir", str(repo), "hash-object", "-w", "--stdin", cwd=repo.parent, input=text)
    by_git = told.decode().strip()
    # Git compresses loose objects at another level than zlib.compress, which tgit uses.
    assert loose(repo, by_git).read_bytes() != zlib.compress(raw("blob", text))
    left = snap(repo, {b"a": b"two\n", b"d/e/f": bytes(range(256))}, old)
    right = snap(repo, {b"a": b"one\n", b"g/big": text}, old)
    merged = snap(repo, {b"a": b"two\n", b"g/big": text}, left, right, message="merge")
    return repo, old, merged, {by_git}


@pytest.mark.parametrize("start", ["empty", "partly", "partly-but-all-sent"])
def test_pack_then_receive_gives_a_repo_git_accepts(start, sender, new_repo, git):
    source, old, tip, by_git = sender
    target = new_repo("target")
    had = []
    if start != "empty":
        had = [old]
        assert receive(target, packed_from(source, transfer.missing(source, [old], [])), [old]) > 0
    oids = transfer.missing(source, [tip], had if start == "partly" else [])
    data = packed_from(source, oids)
    assert data == stream([(oid, loose(source, oid).read_bytes()) for oid in oids])

    refs_before = {k: v for k, v in files_of(target).items() if not k.startswith("objects")}
    new = receive(target, data, [tip], had)
    assert new == len(rev_list(git, source, [tip]) - rev_list(git, source, had))
    assert {k: v for k, v in files_of(target).items() if not k.startswith("objects")} == refs_before
    assert stored(target) == rev_list(git, source, [tip, *had])
    for oid in stored(target):
        assert objects.read_object(target, oid) == objects.read_object(source, oid)
        if oid not in by_git:
            assert loose(target, oid).read_bytes() == loose(source, oid).read_bytes()

    after = files_of(target)
    assert receive(target, data, [tip], had) == 0
    assert files_of(target) == after

    (target / "refs" / "heads" / "main").write_bytes(tip.encode() + b"\n")
    args = ("--git-dir", str(target), "fsck", "--strict", "--no-progress")
    told = git(*args, cwd=target.parent, check=False)
    assert (told.returncode, told.stdout, told.stderr) == (0, b"", b"")


def test_an_empty_stream_for_a_complete_want_stores_nothing(sender):
    source, _, tip, _ = sender
    empty = packed_from(source, [])
    assert empty == MAGIC + bytes(24)
    before = files_of(source)
    assert receive(source, empty, [tip]) == 0
    assert receive(source, empty, [tip], [tip]) == 0
    assert files_of(source) == before


# --- pack alone ---------------------------------------------------------------------


@pytest.mark.parametrize("bad", [ABSENT, "nope"])
def test_pack_is_lazy_and_refuses_a_missing_object(bad, new_repo):
    repo = new_repo("a")
    rng = random.Random(0)
    oids = [blob(repo, rng.randbytes(200_000)) for _ in range(8)]
    pieces = iter(transfer.pack(repo, [*oids, bad]))
    assert isinstance(next(pieces), bytes)  # the bad object hasn't been looked at yet
    with pytest.raises(TgitError):
        for _ in pieces:
            pass


# --- a damaged stream ----------------------------------------------------------------


@pytest.fixture(scope="module")
def good(tmp_path_factory):
    """(stream, wanted commit): a few commits, a merge and nested folders."""
    repo = init(tmp_path_factory.mktemp("good"))
    base = snap(repo, {b"a": b"1\n", b"d/e/f": b"deep\n"})
    left = snap(repo, {b"a": b"2\n", b"d/e/f": b"deep\n"}, base, message="left")
    right = snap(repo, {b"a": b"1\n", b"d/g": b""}, base, message="right")
    tip = snap(repo, {b"a": b"2\n", b"d/g": b""}, left, right, message="merge")
    return packed_from(repo, transfer.missing(repo, [tip], [])), tip


def test_the_good_stream_is_accepted(good, new_repo):
    data, tip = good
    assert receive(new_repo("t"), data, [tip]) == len(records_of(data))


def test_a_stream_cut_at_any_length_is_refused(good, new_repo):
    data, tip = good
    target = new_repo("t")
    before = files_of(target)
    for length in range(len(data)):
        try:
            receive(target, data[:length], [tip])
        except transfer.BadStream:
            pass
        else:
            pytest.fail(f"accepted a stream cut to {length} of {len(data)} bytes")
        assert files_of(target) == before, length


def test_a_stream_with_any_byte_changed_is_refused(good, new_repo):
    """Every field of every record: magic, hash, length, data, end and count."""
    data, tip = good
    target = new_repo("t")
    before = files_of(target)
    original, inside_zlib, start = [], set(), len(MAGIC)
    for _, z in records_of(data):
        original.append(zlib.decompress(z))
        inside_zlib.update(range(start + 24, start + 24 + len(z)))
        start += 24 + len(z)
    for at in range(len(data)):
        changed = data[:at] + bytes([data[at] ^ 0xFF]) + data[at + 1 :]
        try:
            receive(target, changed, [tip])
        except transfer.BadStream:
            assert files_of(target) == before, at
        else:
            # Harmless only inside zlib data, in a bit zlib ignores: the same objects.
            assert at in inside_zlib, f"accepted a change to byte {at}"
            assert [zlib.decompress(z) for _, z in records_of(changed)] == original, at
            target = new_repo(f"t{at}")
            before = files_of(target)


def end(records, count):
    return bytes(20) + count.to_bytes(4, "big")


DAMAGE = {
    "unknown-magic": lambda d, r: b"TGITOBJ2\n" + d[len(MAGIC) :],
    "empty": lambda d, r: b"",
    "wrong-hash": lambda d, r: stream([(ABSENT, r[0][1]), *r[1:]]),
    "hash-of-another": lambda d, r: stream([(r[1][0], r[0][1]), *r[1:]]),
    "count-too-small": lambda d, r: stream(r, len(r) - 1),
    "count-too-big": lambda d, r: stream(r, len(r) + 1),
    "no-end": lambda d, r: d[:-24],
    "one-byte-after": lambda d, r: d + b"\x00",
    "much-after": lambda d, r: d + d,
    "repeated-record": lambda d, r: stream([r[0], *r]),
    "repeated-record-old-count": lambda d, r: stream([r[0], *r], len(r)),
    "bytes-after-zlib": lambda d, r: stream([(r[0][0], r[0][1] + b"junk"), *r[1:]]),
    "zlib-cut": lambda d, r: stream([(r[0][0], r[0][1][:-3]), *r[1:]]),
    "not-zlib": lambda d, r: stream([(r[0][0], b"plain text"), *r[1:]]),
    "no-zlib": lambda d, r: stream([(r[0][0], b""), *r[1:]]),
}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE.keys())
def test_receive_refuses_a_damaged_stream(damage, good, new_repo):
    data, tip = good
    refused(new_repo("t"), damage(data, records_of(data)), [tip])


def holding(record_, mode=b"100644"):
    """(stream, tip): a commit of one tree that names `record_`."""
    root = obj("tree", objects.tree_content([(mode, b"f", record_[0])]))
    tip = obj("commit", commit_bytes(root[0]))
    return stream([record_, root, tip]), tip[0]


def of_tree(data):
    """(stream, tip): a commit of a tree with exactly these bytes."""
    root = obj("tree", data)
    tip = obj("commit", commit_bytes(root[0]))
    return stream([obj("blob", b"x"), root, tip]), tip[0]


def of_commit(data):
    """(stream, tip): the empty tree and a commit with exactly these bytes."""
    tip = obj("commit", data)
    return stream([obj("tree", b""), tip]), tip[0]


X = bytes.fromhex(objects.hash_object("blob", b"x"))
PLAIN = commit_bytes(EMPTY_TREE)
TAG = (
    b"object %s\ntype blob\ntag v1\ntagger Ada <a@b.c> 1 +0000\n\nm\n"
    % EMPTY_BLOB.encode()
)


def test_the_hand_built_streams_are_sound(new_repo):
    """So the refusals below are about the one thing that is wrong."""
    built = [
        holding(obj("blob", b"x")),
        of_tree(b"100644 f\x00" + X),
        of_commit(PLAIN),
    ]
    for number, (data, tip) in enumerate(built):
        assert receive(new_repo(f"t{number}"), data, [tip]) == len(records_of(data))


BAD_OBJECTS = {
    "size-too-big": lambda: holding(packed(b"blob 9\x00x")),
    "size-too-small": lambda: holding(packed(b"blob 0\x00x")),
    "size-10**25": lambda: holding(packed(b"blob %d\x00x" % 10**25)),
    "size-5000-digits": lambda: holding(packed(b"blob " + b"9" * 5000 + b"\x00x")),
    "no-header": lambda: holding(packed(b"just bytes")),
    "unknown-kind": lambda: holding(packed(b"note 1\x00x")),
    "tag": lambda: holding(obj("tag", TAG)),
    "tree-truncated": lambda: of_tree(b"100644 f\x00" + X[:19]),
    "tree-bad-mode": lambda: of_tree(b"10064x f\x00" + X),
    "tree-empty-name": lambda: of_tree(b"100644 \x00" + X),
    "commit-no-header": lambda: of_commit(b"hello\n"),
    "commit-not-utf8": lambda: of_commit(PLAIN.replace(b"\nm\n", b"\n\xff\n")),
    "commit-5000-digit-date": lambda: of_commit(PLAIN.replace(b"1700000000", b"9" * 5000)),
}


@pytest.mark.parametrize("build", BAD_OBJECTS.values(), ids=BAD_OBJECTS.keys())
def test_receive_refuses_an_object_that_is_not_right(build, new_repo):
    data, tip = build()  # no limits, so that no limit hides a missing check
    refused(new_repo("t"), data, [tip])


class Watched(io.FileIO):
    """A file that remembers the biggest read asked of it."""

    biggest = 0

    def read(self, size=-1):
        self.biggest = max(self.biggest, size)
        return super().read(size)


def peak_of(action):
    tracemalloc.start()
    try:
        action()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_a_huge_length_is_refused_without_reading_or_holding_it(tmp_path, new_repo):
    target = new_repo("t")
    path = tmp_path / "huge"
    path.write_bytes(MAGIC + bytes.fromhex(ABSENT) + b"\xff" * 4 + b"abc" + bytes(24))
    before = files_of(target)
    with Watched(path) as file:

        def run():
            with pytest.raises(transfer.BadStream):
                transfer.receive(target, file, [ABSENT], [], limits_of())

        assert peak_of(run) < 5_000_000
        assert file.biggest < 8_000_000
    assert files_of(target) == before


# --- wrong kinds, gaps and order --------------------------------------------------


def wrong_kind(case):
    """(the wrong object with all it needs, the commit that misuses it, what else it needs)."""
    a_blob = obj("blob", b"x")
    a_tree = obj("tree", objects.tree_content([(b"100644", b"f", a_blob[0])]))
    a_commit = obj("commit", commit_bytes(EMPTY_TREE, message="other"))
    empty = obj("tree", b"")

    def with_entry(mode, target):
        root = obj("tree", objects.tree_content([(mode, b"n", target)]))
        return [root], obj("commit", commit_bytes(root[0]))

    if case == "blob-as-the-tree":
        return [a_blob], obj("commit", commit_bytes(a_blob[0])), []
    if case == "commit-as-the-tree":
        return [empty, a_commit], obj("commit", commit_bytes(a_commit[0])), []
    if case == "blob-as-parent":
        return [a_blob], obj("commit", commit_bytes(EMPTY_TREE, a_blob[0])), [empty]
    if case == "tree-as-parent":
        return [a_blob, a_tree], obj("commit", commit_bytes(EMPTY_TREE, a_tree[0])), [empty]
    if case == "tree-as-a-file":
        others, tip = with_entry(b"100644", a_tree[0])
        return [a_blob, a_tree], tip, others
    others, tip = with_entry(b"40000", a_blob[0])
    return [a_blob], tip, others


@pytest.mark.parametrize("where", ["in-the-stream", "already-stored"])
@pytest.mark.parametrize(
    "case",
    [
        "blob-as-the-tree",
        "commit-as-the-tree",
        "blob-as-parent",
        "tree-as-parent",
        "tree-as-a-file",
        "blob-as-a-folder",
    ],
)
def test_receive_refuses_an_object_of_the_wrong_kind(case, where, new_repo):
    wrong, tip, others = wrong_kind(case)
    target = new_repo("t")
    if where == "already-stored":
        for _, data in wrong:
            kind, content = zlib.decompress(data).split(b" ", 1)
            objects.write_object(target, kind.decode(), content.partition(b"\x00")[2])
        wrong = []
    refused(target, stream([*wrong, *others, tip]), [tip[0]])


def linked(repo):
    """blob <- subtree <- tree <- first <- second, each as a record."""
    second = snap(repo, {b"d/f": b"x\n"}, first := snap(repo, {b"d/f": b"x\n"}, message="first"))
    root = named(repo, first)[0]
    sub = named(repo, root)[0]
    order = [named(repo, sub)[0], sub, root, first, second]
    return {
        name: (oid, loose(repo, oid).read_bytes())
        for name, oid in zip(["blob", "sub", "root", "first", "second"], order)
    }


@pytest.mark.parametrize("left_out", ["blob", "sub", "root", "first"])
def test_receive_refuses_a_stream_with_a_hole(left_out, new_repo):
    parts = linked(new_repo("a"))
    tip = parts["second"][0]
    refused(new_repo("t"), stream([r for name, r in parts.items() if name != left_out]), [tip])


@pytest.mark.parametrize(
    "order",
    [
        "sub blob root first second",
        "blob root sub first second",
        "blob sub first root second",
        "blob sub root second first",
        "second blob sub root first",
    ],
    ids=["tree-before-blob", "tree-before-subtree", "commit-before-tree", "child-first", "tip-first"],
)
def test_receive_refuses_the_wrong_order(order, new_repo):
    parts = linked(new_repo("a"))
    refused(new_repo("t"), stream([parts[n] for n in order.split()]), [parts["second"][0]])


@pytest.mark.parametrize("want", ["absent", "blob", "tree", "nope", "../x"])
def test_receive_refuses_a_want_that_is_no_commit(want, new_repo):
    parts = linked(new_repo("a"))
    want = {"absent": ABSENT, "blob": parts["blob"][0], "tree": parts["root"][0]}.get(want, want)
    refused(new_repo("t"), stream(list(parts.values())), [parts["second"][0], want])


# --- leftovers in the receiver, which may have gaps -------------------------------


def leftover(repo):
    """A complete commit that no label reaches, and {what can get lost: (hash, kind, data)}."""
    base = snap(repo, {b"base": b"b\n"}, message="base")
    tip = snap(repo, {b"d/e/f": b"deep\n"}, base, message="leftover")
    lost = {"parent": base, "tree": named(repo, tip)[0], "deep-blob": blob(repo, b"deep\n")}
    return tip, {name: (oid, *objects.read_object(repo, oid)) for name, oid in lost.items()}


def on_top(tip):
    """(stream of one commit and its tree, its hash)."""
    child = obj("commit", commit_bytes(EMPTY_TREE, tip))
    return stream([obj("tree", b""), child]), child[0]


@pytest.mark.parametrize("sent", ["a-commit-on-top", "nothing"])
@pytest.mark.parametrize("gap", ["parent", "tree", "deep-blob", "damaged-blob"])
def test_receive_does_not_trust_a_leftover_with_a_gap(gap, sent, new_repo):
    target = new_repo("t")
    tip, lost = leftover(target)
    if gap == "damaged-blob":
        loose(target, lost["deep-blob"][0]).write_bytes(b"")
    else:
        loose(target, lost[gap][0]).unlink()
    data, want = on_top(tip) if sent == "a-commit-on-top" else (stream([]), tip)
    refused(target, data, [want], error=TgitError if gap == "damaged-blob" else None)


def test_receive_checks_the_kind_of_an_object_it_already_knows(new_repo):
    """A stored tree names X as a folder, but the stream brings X as a blob."""
    target = new_repo("t")
    brought = obj("blob", b"x")
    root = tree(target, (b"40000", b"d", brought[0]))
    tip = obj("commit", commit_bytes(root))
    refused(target, stream([brought, tip]), [tip[0]])


@pytest.mark.parametrize("labelled", [False, True], ids=["loose", "in-tips"])
def test_receive_accepts_a_commit_on_a_complete_one(labelled, new_repo):
    target = new_repo("t")
    tip, _ = leftover(target)
    data, want = on_top(tip)
    assert receive(target, data, [want], [tip] if labelled else []) == 2
    assert receive(target, stream([]), [tip]) == 0


@pytest.mark.parametrize("gap", ["parent", "tree", "deep-blob"])
def test_receive_accepts_a_stream_that_closes_the_gap_first(gap, new_repo):
    target = new_repo("t")
    tip, lost = leftover(target)
    oid, kind, content = lost[gap]
    need = [obj(kind, content)]
    loose(target, oid).unlink()
    data, want = on_top(tip)
    assert receive(target, stream([*need, *records_of(data)]), [want]) == 3
    assert oid in stored(target)


@pytest.mark.parametrize("damage", ["empty", "not-zlib", "another-object", "bytes-after"])
def test_receive_refuses_to_build_on_a_damaged_copy_of_a_sent_object(damage, good, new_repo):
    data, tip = good
    target = new_repo("t")
    oid, right = records_of(data)[0]
    loose(target, oid).parent.mkdir()
    bad = {
        "empty": b"",
        "not-zlib": b"junk",
        "another-object": zlib.compress(raw("blob", b"?")),
        "bytes-after": right + b"junk",
    }
    loose(target, oid).write_bytes(bad[damage])
    refused(target, data, [tip], error=TgitError)


# --- unreached objects, modes and tree rules --------------------------------------


def test_receive_stores_and_counts_objects_no_want_reaches(good, new_repo):
    data, tip = good
    spare = obj("blob", b"spare")
    root = obj("tree", objects.tree_content([(b"100644", b"s", spare[0])]))
    extra = [spare, root, obj("commit", commit_bytes(root[0]))]
    records = [*records_of(data), *extra]
    target = new_repo("t")
    assert receive(target, stream(records), [tip]) == len(records)
    assert stored(target) == {oid for oid, _ in records}


@pytest.mark.parametrize("case", ["tree-without-blob", "commit-without-parent", "tree-too-early"])
def test_receive_refuses_an_unreached_object_that_breaks_the_order(case, good, new_repo):
    data, tip = good
    spare = obj("blob", b"spare")
    root = obj("tree", objects.tree_content([(b"100644", b"s", spare[0])]))
    extra = {
        "tree-without-blob": [root],
        "commit-without-parent": [obj("commit", commit_bytes(tip, ABSENT))],
        "tree-too-early": [root, spare],
    }[case]
    refused(new_repo("t"), stream([*records_of(data), *extra]), [tip])


def entry(mode, name, oid):
    return b"%s %s\x00%s" % (mode, name, bytes.fromhex(oid))


BLOB = obj("blob", b"x")
SUB = obj("tree", entry(b"100644", b"f", BLOB[0]))
OTHER = obj("commit", commit_bytes(EMPTY_TREE, message="other"))
F, D = (b"100644", BLOB[0]), (b"40000", SUB[0])  # a file and a folder


def with_root(data):
    """(records, tip): a commit of a tree with these bytes, all it can name sent first."""
    root = obj("tree", data)
    tip = obj("commit", commit_bytes(root[0]))
    return [BLOB, SUB, obj("tree", b""), OTHER, root, tip], tip[0]


BAD_MODES = {
    "100755": BLOB,
    "120000": BLOB,
    "160000": OTHER,
    "040000": SUB,
    "100664": BLOB,
}


@pytest.mark.parametrize("mode", BAD_MODES)
def test_only_the_modes_100644_and_40000_are_taken(mode, new_repo):
    records, tip = with_root(entry(mode.encode(), b"n", BAD_MODES[mode][0]))
    refused(new_repo("t"), stream(records), [tip])

    repo = new_repo("stored")
    for _, data in records:
        kind, content = zlib.decompress(data).split(b" ", 1)
        objects.write_object(repo, kind.decode(), content.partition(b"\x00")[2])
    with pytest.raises(TgitError):
        transfer.reachable(repo, [tip])
    with pytest.raises(TgitError):
        transfer.missing(repo, [tip], [])
    mine = snap(repo, {b"mine": b"m\n"})
    assert set(transfer.missing(repo, [mine], [tip])) == set(transfer.reachable(repo, [mine]))


BAD_TREES = {
    "unsorted": [(F, b"b"), (F, b"a")],
    "folder-a-before-a.b": [(D, b"a"), (F, b"a.b")],
    "file-twice": [(F, b"a"), (F, b"a")],
    "file-and-folder": [(F, b"a"), (D, b"a")],
    "file-and-folder-apart": [(F, b"a"), (F, b"a.b"), (D, b"a")],
    "slash": [(F, b"a/b")],
    "dot": [(F, b".")],
    "dot-dot": [(D, b"..")],
}
# Names that mean the repo folder itself, in any case spelling, short forms included.
for name in (".git", ".GIT", ".tgit", ".tGit", "git~1", "GIT~1", "tgit~1", "TGit~1"):
    BAD_TREES[f"file-{name}"] = [(F, name.encode())]
    BAD_TREES[f"folder-{name}"] = [(D, name.encode())]


def tree_of(entries):
    return b"".join(entry(mode, name, oid) for (mode, oid), name in entries)


@pytest.mark.parametrize("entries", BAD_TREES.values(), ids=BAD_TREES.keys())
def test_receive_refuses_a_tree_git_would_not_write(entries, new_repo):
    records, tip = with_root(tree_of(entries))
    refused(new_repo("t"), stream(records), [tip])


def test_receive_accepts_names_that_only_look_wrong(new_repo):
    names = [(F, b"..a"), (F, b".gitignore"), (F, b".tgitx"), (F, b"a.b"), (D, b"a")]
    # Bad only on Windows, or only alike: these are fine.
    names += [(F, b"a:b"), (F, b"a\\b"), (F, b"git"), (F, b"git~2"), (F, b"nul")]
    records, tip = with_root(tree_of(names))
    assert receive(new_repo("t"), stream(records), [tip]) == len(records)


def test_receive_reads_and_counts_from_the_current_position(good, new_repo):
    data, tip = good
    target = new_repo("t")
    before = files_of(target)

    def at_position(limit):
        file = io.BytesIO(b"a line before\n" + data)
        file.seek(14)
        return transfer.receive(target, file, [tip], [], limits_of(stream=limit))

    with pytest.raises(transfer.TooLarge):
        at_position(len(data) - 1)
    assert files_of(target) == before
    assert at_position(len(data)) == len(records_of(data))


# --- limits -------------------------------------------------------------------------


@pytest.fixture(scope="module")
def bombs():
    """{name: (stream, tip)}: zeros by the hundred MB in little space, true and false sizes."""
    built = {}
    # b"blob 24\x00" is 8 bytes: sizes 23, 24 and 25 claim 31, 32 and 33 bytes with it.
    sizes = [("honest", 500 << 20, 500), ("lying", 5, 500)]
    sizes += [(f"claims-{n + 8}", n, 200) for n in (23, 24, 25)]
    for name, claimed, megabytes in sizes:
        header = b"blob %d\x00" % claimed
        name_hash, packer = hashlib.sha1(header), zlib.compressobj(9)
        parts, chunk = [packer.compress(header)], bytes(1 << 20)
        for _ in range(megabytes):
            name_hash.update(chunk)
            parts.append(packer.compress(chunk))
        parts.append(packer.flush())
        bomb = (name_hash.hexdigest(), b"".join(parts))
        root = obj("tree", objects.tree_content([(b"100644", b"f", bomb[0])]))
        tip = obj("commit", commit_bytes(root[0]))
        built[name] = stream([bomb, root, tip]), tip[0]
    return built


@pytest.mark.parametrize(
    "name, limits, error",
    [
        ("honest", {"object": 1 << 20}, "TooLarge"),
        ("honest", {"total": 1 << 20}, "TooLarge"),
        ("lying", {"object": 1 << 20}, "BadStream"),
        ("lying", {}, "BadStream"),
        ("claims-31", {}, "BadStream"),
        ("claims-32", {}, "BadStream"),  # the whole of what is read to find the header
        ("claims-33", {}, "BadStream"),
    ],
    ids=["object-limit", "total-limit", "lying", "lying-without-a-limit",
         "claims-31", "claims-32", "claims-33"],  # fmt: skip
)
def test_a_zip_bomb_is_refused_in_little_memory(name, limits, error, bombs, new_repo):
    data, tip = bombs[name]
    target = new_repo("t")
    error = getattr(transfer, error)
    peak = peak_of(lambda: refused(target, data, [tip], limits=limits_of(**limits), error=error))
    assert peak < 6 << 20


# tracemalloc sees only part of what the regex engine takes, so a child process measures
# the peak of its own memory around `receive`.
MEASURE = """
import ctypes, sys
from ctypes import wintypes
from pathlib import Path
from tgit import transfer

class Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)]
    _fields_ += [(f"n{i}", ctypes.c_size_t) for i in range(7)] + [("peak", ctypes.c_size_t)]

def peak():
    counters = Counters(cb=ctypes.sizeof(Counters))
    kernel, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    process = kernel.GetCurrentProcess()
    assert psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb)
    return counters.peak  # PeakPagefileUsage: committed memory

repo, path, want = sys.argv[1:]
with open(path, "rb") as file:
    before = peak()
    try:
        transfer.receive(Path(repo), file, [want], [], transfer.Limits(None, None, None, None))
    except transfer.BadStream:
        pass  # refusing such a commit is as good as taking it
    print(peak() - before)
"""


@pytest.mark.parametrize("line", [b"\nx", b"\nxyz"], ids=["x", "xyz"])
def test_a_commit_of_millions_of_header_lines_takes_little_memory(line, tmp_path, new_repo):
    content = PLAIN.replace(b"\n\nm\n", line * 2_000_000 + b"\n\nm\n")
    data, tip = of_commit(content)
    target = new_repo("t")
    (tmp_path / "stream").write_bytes(data)
    (tmp_path / "measure.py").write_bytes(MEASURE.encode())
    args = [sys.executable, tmp_path / "measure.py", target, tmp_path / "stream", tip]
    told = subprocess.run(args, capture_output=True, check=False)
    assert told.returncode == 0, told.stderr.decode(errors="replace")
    used = int(told.stdout)
    assert used < 12 * len(content), f"{used / len(content):.0f} times the unpacked size"


class Furthest(io.BytesIO):
    """A stream that remembers how far into it anything was read."""

    furthest = 0

    def read(self, size=-1):
        piece = super().read(size)
        self.furthest = max(self.furthest, self.tell())
        return piece


def test_the_total_limit_stops_the_first_pass_as_soon_as_it_is_passed(new_repo):
    """40 blobs of 1 MB, 4 MB packed, of which the limit allows three."""
    rng = random.Random(0)
    blobs = [obj("blob", rng.randbytes(100_000) + bytes(900_000)) for _ in range(40)]
    file = Furthest(stream(blobs))
    target = new_repo("t")
    before = files_of(target)

    def run():
        with pytest.raises(transfer.TooLarge):
            transfer.receive(target, file, [ABSENT], [], limits_of(total=3_000_000))

    assert peak_of(run) < 8 << 20
    assert file.furthest < len(file.getvalue()) // 2
    assert files_of(target) == before


@pytest.mark.parametrize("which", ["stream", "object", "total", "count"])
def test_a_limit_allows_exactly_itself_and_not_one_less(which, good, new_repo):
    data, tip = good
    records = records_of(data)
    contents = [len(zlib.decompress(z).partition(b"\x00")[2]) for _, z in records]
    exact = {
        "stream": len(data),  # the whole stream, magic and end included
        "object": max(contents),
        "total": sum(contents),  # headers don't count
        "count": len(records),
    }[which]
    target = new_repo("t")
    less = limits_of(**{which: exact - 1})
    refused(target, data, [tip], limits=less, error=transfer.TooLarge)
    assert receive(target, data, [tip], limits=limits_of(**{which: exact})) == len(records)


@pytest.mark.parametrize(
    "sizes, limits",
    [([200], {"object": 100, "total": 10_000}), ([100, 100], {"object": 120, "total": 150})],
    ids=["over-object-under-total", "under-object-over-what-is-left"],
)
def test_the_object_and_total_limits_both_hold(sizes, limits, new_repo):
    blobs = [obj("blob", bytes([65 + n]) * size) for n, size in enumerate(sizes)]
    refused(new_repo("t"), stream(blobs), [], limits=limits_of(**limits), error=transfer.TooLarge)


@pytest.mark.parametrize("kind, mode", [("blob", b"100644"), ("tree", b"40000")])
def test_an_object_limit_of_0_allows_empty_content(kind, mode, new_repo):
    """A commit is never empty, so it has to be in the receiver already."""
    target = new_repo("t")
    empty = obj(kind, b"")
    tip = commit(target, tree(target, (mode, b"e", empty[0])))
    assert receive(target, stream([empty]), [tip], limits=limits_of(object=0)) == 1


def test_too_large_is_a_kind_of_bad_stream():
    assert issubclass(transfer.TooLarge, transfer.BadStream)
    assert issubclass(transfer.BadStream, TgitError)


# --- depth ---------------------------------------------------------------------------


def put(repo, kind, data):
    """write_object without temp file and rename, packed fast: for thousands of objects."""
    whole = raw(kind, data)
    oid = hashlib.sha1(whole).hexdigest()
    path = loose(repo, oid)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(zlib.compress(whole, 1))
    return oid


# Antivirus makes each new file cost about 20 ms here, so 5,000 commits take minutes. By
# default the history is short and Python's recursion limit is lowered far below it, which
# catches recursion just the same. TGIT_FULL_DEPTH=1 runs the full sizes.
FULL = os.environ.get("TGIT_FULL_DEPTH") == "1"
COMMITS, FOLDERS = (5000, 3000) if FULL else (150, 150)


@pytest.fixture
def shallow_stack():
    """Room for about 80 more calls: recursion over the history or folders would fail."""
    limit = sys.getrecursionlimit()
    if not FULL:
        sys.setrecursionlimit(len(inspect.stack(0)) + 80)
    yield
    sys.setrecursionlimit(limit)


def commits_in_a_row(repo):
    root = put(repo, "tree", b"")
    tip = put(repo, "commit", commit_bytes(root))
    for _ in range(COMMITS - 1):
        previous, tip = tip, put(repo, "commit", commit_bytes(root, tip))
    return tip, previous, COMMITS + 1


def folders_in_folders(repo):
    oid, mode = put(repo, "blob", b"bottom\n"), b"100644"
    for _ in range(FOLDERS):
        oid, mode = put(repo, "tree", objects.tree_content([(mode, b"d", oid)])), b"40000"
    first = put(repo, "commit", commit_bytes(oid))
    return put(repo, "commit", commit_bytes(oid, first)), first, FOLDERS + 3


@pytest.mark.parametrize(
    "build", [commits_in_a_row, folders_in_folders], ids=["commits", "folders"]
)
def test_depth_needs_no_recursion(build, new_repo, shallow_stack):
    source, target = new_repo("a"), new_repo("t")
    started = time.monotonic()
    tip, previous, count = build(source)
    made = time.monotonic()
    oids = transfer.missing(source, [tip], [])
    assert len(oids) == count
    assert transfer.missing(source, [tip], [previous]) == [tip]
    assert receive(target, packed_from(source, oids), [tip]) == count
    assert receive(target, stream([]), [tip]) == 0  # the walk over what is stored is deep too
    assert len(transfer.reachable(target, [tip])) == count
    print(f"\n{build.__name__}: {count} objects made in {made - started:.1f} s, "
          f"moved in {time.monotonic() - made:.1f} s")  # fmt: skip


# --- interruption --------------------------------------------------------------------


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_an_interrupted_receive_leaves_a_sound_repo(failure, good, new_repo, monkeypatch):
    data, tip = good
    calm = new_repo("calm")
    total = receive(calm, data, [tip])
    real = os.replace
    for nth in range(1, total + 1):
        target = new_repo(f"t{nth}")
        calls = []

        def replace(*args, **kwargs):
            calls.append(args)
            if len(calls) == nth:
                raise failure("disk trouble")
            return real(*args, **kwargs)

        expected = (OSError, TgitError) if failure is OSError else failure
        with monkeypatch.context() as patched:
            patched.setattr(os, "replace", replace)
            with pytest.raises(expected):
                receive(target, data, [tip])
        for path in (target / "objects").rglob("*"):
            assert path.is_dir() or re.fullmatch("[0-9a-f]{38}", path.name), path
        kept = stored(target)
        for oid in kept:  # named() also reads each object, checking it
            assert set(named(target, oid)) <= kept, (nth, oid)
        assert receive(target, data, [tip]) == total - len(kept)
        assert files_of(target) == files_of(calm)
