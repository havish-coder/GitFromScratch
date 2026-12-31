"""M5b section 5: writing packs. Real Git judges every pack and every index.

Run a part with -k: test_make_, test_stream_, test_check_, test_index_, test_keep_.

What the contract leaves open, and what is assumed here:
- `check` gives the checksum as bytes or as 40 hex digits: the tests take either, and hand
  it back to `index` and `keep` as it came.
- `Entry.kind` is "commit", "tree", "blob" or "tag", for a delta the kind it resolves to.
- A hint is bytes (tree names are bytes in tgit), b"" where there is none.
- The constants are `packing.MAX_DELTA`, `MAX_DEPTH`, `WINDOW`, `WINDOW_BYTES`
  and `BUDGET`, read when used.
"""

import hashlib
import importlib
import os
import random
import re
import struct
import subprocess
import sys
import time
import zlib
from collections import namedtuple
from itertools import count
from pathlib import Path

import pytest

from conftest import run_git
from test_delta import copy, insert, make_delta
from test_packfile import (
    BROKEN,
    OFS,
    REF,
    Entry,
    appending,
    bare,
    blob_oid,
    build_idx,
    build_pack,
    chain,
    checksummed,
    number,
    oid_of,
    peak_of,
    place,
    small,
    whole,
    within,
    writable,
)

MIB = 1 << 20


@pytest.fixture
def packing():
    import tgit.packing

    return tgit.packing


@pytest.fixture
def delta():
    import tgit.delta

    return tgit.delta


@pytest.fixture
def packfile(monkeypatch):
    import tgit.packfile

    monkeypatch.setattr(tgit.packfile, "CACHE", 0)  # a kept object would hide damage
    return tgit.packfile


# --- reading what was written, without tgit --------------------------------------


def parse(data):
    """{start: (type, size, base, compressed bytes, end)}; base: a position or a name."""
    out, at = {}, 12
    for _ in range(int.from_bytes(data[8:12], "big")):
        start, byte = at, data[at]
        kind, size, shift, at = (byte >> 4) & 7, byte & 15, 4, at + 1
        while byte & 128:
            byte, at = data[at], at + 1
            size |= (byte & 127) << shift
            shift += 7
        base = None
        if kind == OFS:
            byte, at = data[at], at + 1
            distance = byte & 127
            while byte & 128:
                byte, at = data[at], at + 1
                distance = ((distance + 1) << 7) | (byte & 127)
            base = start - distance
        elif kind == REF:
            base, at = data[at : at + 20].hex(), at + 20
        stream, fed = zlib.decompressobj(), at
        while not stream.eof:
            stream.decompress(data[fed : fed + 4096])
            fed += 4096
        end = min(fed, len(data)) - len(stream.unused_data)
        out[start] = (kind, size, base, data[at:end], end)
        at = end
    return out


Row = namedtuple("Row", "kind size start end depth base type payload")


def rows_of(repo, pack):
    """{name: Row} of a pack that has its index, from `git verify-pack -v`."""
    entries = parse(pack.read_bytes())
    rows = {}
    for line in run_git("verify-pack", "-v", str(pack), cwd=repo).decode().splitlines():
        f = line.split()
        if len(f) < 5 or len(f[0]) != 40:
            continue
        start = int(f[4])
        depth, base = (int(f[5]), f[6]) if len(f) > 5 else (0, None)
        kind, _, _, payload, end = entries[start]
        assert start + int(f[3]) == end
        rows[f[0]] = Row(f[1], int(f[2]), start, end, depth, base, kind, payload)
    return rows


def contents(repo):
    """{name: (kind, content)} of everything Git sees in `repo`."""
    out = run_git("cat-file", "--batch-all-objects", "--batch", cwd=repo)
    found, at = {}, 0
    while at < len(out):
        end = out.index(b"\n", at)
        oid, kind, size = out[at:end].split()
        found[oid.decode()] = (kind.decode(), out[end + 1 : end + 1 + int(size)])
        at = end + int(size) + 2
    return found


_folders = count()


def judged(tmp_path, data, expected=None):
    """{name: Row} of a pack, after Git has indexed and verified it in an empty repo.

    `index-pack` without --fix-thin refuses a base that isn't there. With `expected`,
    Git must find exactly these objects in it, with these contents.
    """
    assert data[:8] == b"PACK\0\0\0\2"
    assert data[-20:] == hashlib.sha1(data[:-20]).digest()
    repo = bare(tmp_path / f"judge{next(_folders)}")
    pack = repo / "objects" / "pack" / f"pack-{data[-20:].hex()}.pack"
    pack.parent.mkdir(parents=True, exist_ok=True)
    pack.write_bytes(data)
    run_git("index-pack", str(pack), cwd=repo)
    rows = rows_of(repo, pack)
    assert len(rows) == int.from_bytes(data[8:12], "big")
    for oid, row in rows.items():
        if row.base:  # a base comes before what builds on it (Git wouldn't mind a REF)
            assert rows[row.base].start < row.start, f"{oid} is written before its base"
            assert row.type == OFS, "a base in the pack is named by its distance"
    if expected is not None:
        assert contents(repo) == expected
    return rows


def deltas(rows):
    return {oid for oid, row in rows.items() if row.base}


def deepest(rows):
    return max((row.depth for row in rows.values()), default=0)


# --- making repos ----------------------------------------------------------------


def store(repo, *datas, kind="blob"):
    """Store loose objects; {name: (kind, content)}."""
    from tgit import objects

    (repo / "objects").mkdir(parents=True, exist_ok=True)
    return {objects.write_object(repo, kind, data): (kind, data) for data in datas}


def packed(repo, entries):
    """A hand-made pack in `repo`, with its index; the path of the .pack."""
    pack, rows = build_pack(entries)
    return place(repo, pack, build_idx(rows, pack[-20:]))[0]


def one(data):
    """A pack entry that holds a blob whole."""
    return whole("blob", data)


def emit(packing, repo, objects_, hint=b""):
    """The whole pack that `stream` gives for these names (or (name, hint) pairs)."""
    asked = [o if isinstance(o, tuple) else (o, hint) for o in objects_]
    return b"".join(packing.stream(repo, asked))


def noise(seed, length):
    return random.Random(seed).randbytes(length)


def text(seed, lines):
    rng = random.Random(seed)
    return b"".join(b"line %d %d\n" % (i, rng.getrandbits(40)) for i in range(lines))


def calls_of_make(monkeypatch, packing, delta):
    """A list that gets (base, new) for every call of `delta.make`."""
    real, calls = delta.make, []

    def spy(base, new, limit):
        calls.append((base.data, new))
        return real(base, new, limit)

    monkeypatch.setattr(delta, "make", spy)
    if getattr(packing, "make", None) is real:  # imported by name
        monkeypatch.setattr(packing, "make", spy)
    return calls


# --- make ------------------------------------------------------------------------


def edited(rng, data):
    out = bytearray(data)
    for _ in range(rng.randrange(1, 5)):
        at = rng.randrange(len(out) + 1)
        how = rng.randrange(4)
        if how == 0:
            out[at:at] = rng.randbytes(rng.randrange(1, 40))
        elif how == 1:
            del out[at : at + rng.randrange(1, 200)]
        elif how == 2:
            out[at : at + 3] = rng.randbytes(3)
        else:
            out += out[at : at + rng.randrange(1, 100)]
    return bytes(out)


def pairs(rng, number_):
    lengths = [0, 1, 2, 15, 16, 17, 31, 32, 33, 47, 48, 49]
    for i in range(number_):
        how = i % 6
        if how == 0:  # unrelated bytes, short
            yield rng.randbytes(rng.randrange(60)), rng.randbytes(rng.randrange(60))
        elif how == 1:  # around the borders of a block
            base = rng.randbytes(rng.choice(lengths))
            yield base, rng.choice([base, base[1:], base + b"x", b"x" + base, base[:16] + base])
        elif how == 2:
            base = text(i, rng.randrange(1, 60))
            yield base, edited(rng, base)
        elif how == 3:  # few different bytes: many places look alike
            base = bytes(rng.choice(b"ab") for _ in range(rng.randrange(300)))
            yield base, edited(rng, base)
        elif how == 4:
            base = rng.randbytes(rng.randrange(2000))
            yield base, rng.choice([base, b"", edited(rng, base)])
        else:
            yield rng.choice([b"", rng.randbytes(100)]), rng.choice([b"", rng.randbytes(100)])


def checked_make(delta, base, new, limit):
    made = delta.make(delta.Base(base), new, limit)
    if made is not None:
        assert len(made) < limit
        assert delta.apply(base, made) == new
    return made


def test_make_random_pairs_apply_back_and_stay_under_the_limit(delta):
    rng = random.Random(11)
    for case, (base, new) in enumerate(pairs(rng, 3000)):
        prepared = delta.Base(base)
        assert prepared.data == base
        roomy = 2 * len(new) + 64  # enough to insert everything
        made = delta.make(prepared, new, roomy)
        assert made is not None and len(made) < roomy, case
        assert delta.apply(base, made) == new, case
        assert delta.make(prepared, new, roomy) == made, case  # the same prepared base
        assert delta.make(delta.Base(base), new, roomy) == made, case  # and a fresh one
        for limit in (len(made), len(new) // 2, rng.randrange(roomy), 1, 0):
            checked_make(delta, base, new, limit)


def test_make_of_an_appended_line_in_a_57_kb_text_is_tiny(delta):
    base = text(1, 2500)
    assert 55_000 < len(base) < 60_000
    made = checked_make(delta, base, base + b"one more line\n", 100)
    assert made is not None


@pytest.mark.parametrize("where", ["front", "middle", "cut"])
def test_make_finds_equal_bytes_at_any_position(delta, where):
    base = noise(2, 30_000)
    new = {
        "front": b"12345" + base,
        "middle": base[:14_999] + b"new" + base[14_999:],
        "cut": base[:100] + base[113:],
    }[where]
    assert checked_make(delta, base, new, 100) is not None


@pytest.mark.parametrize("length", [65_535, 65_536, 65_537, 200_000, 3 * 65_536])
def test_make_of_long_equal_bytes_copies_them(delta, length):
    base = noise(3, length)
    assert checked_make(delta, base, base, 80) is not None


def test_make_copies_from_beyond_16_mib(delta):
    base = noise(4, 16 * MIB + 200_000)
    new = base[16 * MIB + 1000 : 16 * MIB + 101_000]
    assert checked_make(delta, base, new, 100) is not None


def test_make_deltas_are_resolved_by_git(tmp_path, delta):
    rng = random.Random(12)
    entries, expected = [], {}
    for base, new in pairs(rng, 400):
        made = delta.make(delta.Base(base), new, 2 * len(new) + 64)
        if len(made) < 4:  # Git refuses so short a delta (empty to empty)
            continue
        if blob_oid(base) not in expected:
            entries.append(one(base))
            expected[blob_oid(base)] = ("blob", base)
        if blob_oid(new) not in expected:
            entries.append(Entry(blob_oid(new), REF, made, base=blob_oid(base)))
            expected[blob_oid(new)] = ("blob", new)
    repo = bare(tmp_path / "r")
    packed(repo, entries)
    assert contents(repo) == expected


def test_make_with_a_prepared_base_does_not_prepare_it_again(delta):
    data = noise(5, 4 * MIB)
    base = delta.Base(data)

    def many():
        for i in range(1000):
            made = delta.make(base, data[i * 100 : i * 100 + 200], 100)
            assert made is not None

    within(20, many)


def breaks(length):
    """Zeros with another byte after every 16."""
    return (bytes(16) + b"x") * (length // 17)


def look_alikes(length):
    """Every block of 16 starts alike and ends in its own number: many candidates."""
    return b"".join(b"A" * 12 + b"%08d" % i for i in range(length // 20))


HOSTILE = {
    "zeros": (bytes, bytes),
    "one-short-pattern": (lambda n: b"abc" * (n // 3), lambda n: b"abc" * (n // 3)),
    "one-period-off": (lambda n: b"0123456789abcdefg" * (n // 17),
                       lambda n: b"123456789abcdefg0" * (n // 17)),
    "zeros-with-breaks": (bytes, breaks),
    "many-candidates": (look_alikes, lambda n: b"A" * n),
    "nothing-alike": (bytes, lambda n: noise(6, n)),
}


@pytest.mark.parametrize("make_base, make_new", HOSTILE.values(), ids=HOSTILE.keys())
def test_make_takes_time_in_step_with_the_length_for_hostile_bytes(delta, make_base, make_new):
    def fastest(length):
        base, new = make_base(length), make_new(length)
        times = []
        for _ in range(3):
            start = time.perf_counter()
            made = delta.make(delta.Base(base), new, 2 * len(new) + 64)
            times.append(time.perf_counter() - start)
            if times[-1] > 2:
                break
        assert delta.apply(base, made) == new
        return min(times)

    short, long = within(60, lambda: (fastest(1 << 16), fastest(1 << 20)))
    # 16 times the bytes: in step is 16, base times new is 256. A floor against the noise.
    assert long < max(64 * short, 0.3)


# --- stream: the normal case -----------------------------------------------------


def every_kind(repo):
    """Loose objects of all kinds, with an empty file, an empty tree and nested folders."""
    found = store(repo, b"", b"hello\n", bytes(range(256)) * 40, text(7, 300))
    (empty_blob, hello, binary, _) = found
    found.update(store(repo, b"", kind="tree"))
    inner = b"100644 a\0" + bytes.fromhex(hello)
    found.update(store(repo, inner, kind="tree"))
    outer = b"100644 bin\0" + bytes.fromhex(binary) + b"40000 sub\0"
    outer += bytes.fromhex(oid_of("tree", inner))
    found.update(store(repo, outer, kind="tree"))
    commit = b"tree %s\n\nm\n" % oid_of("tree", outer).encode()
    found.update(store(repo, commit, kind="commit"))
    tag = b"object %s\ntype blob\ntag t\n\nx\n" % empty_blob.encode()
    found.update(store(repo, tag, kind="tag"))
    return found


def test_stream_of_loose_objects_of_every_kind_is_accepted_by_git(packing, tmp_path):
    expected = every_kind(tmp_path / "r")
    asked = [(oid, b"") for oid in expected]
    chunks = packing.stream(tmp_path / "r", asked)
    assert iter(chunks) is chunks
    judged(tmp_path, b"".join(chunks), expected)


def test_stream_of_nothing_is_an_empty_pack(packing, tmp_path):
    store(tmp_path / "r")
    data = emit(packing, tmp_path / "r", [])
    assert data == checksummed(struct.pack(">4sII", b"PACK", 2, 0))
    path = tmp_path / "p.pack"
    path.write_bytes(data)
    with open(path, "rb") as file:
        assert list(packing.check(file)[0]) == []


def test_stream_stores_similar_loose_versions_as_deltas(packing, tmp_path):
    versions = [text(8, 200) + b"v\n" * i for i in range(6)]
    expected = store(tmp_path / "r", *versions)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected, b"f"), expected)
    assert len(deltas(rows)) == 5


def test_stream_of_an_object_that_is_not_stored_is_an_error(packing, tmp_path):
    from tgit.repo import TgitError

    store(tmp_path / "r", b"x")
    with pytest.raises(TgitError, match="1" * 40):
        emit(packing, tmp_path / "r", ["1" * 40])


def test_stream_of_a_damaged_loose_object_is_an_error(packing, tmp_path):
    from tgit.repo import TgitError

    (oid,) = store(tmp_path / "r", text(9, 50))
    path = tmp_path / "r" / "objects" / oid[:2] / oid[2:]
    writable(path)
    path.write_bytes(path.read_bytes()[:-3])
    with pytest.raises(TgitError, match=oid):
        emit(packing, tmp_path / "r", [oid])


# --- stream: entries of our packs are used as they are ---------------------------


def versions_stream(number_, lines):
    """For fast-import: many versions of a file, each with one more changed line, and
    beside it a folder, an empty file and a binary one."""
    rng = random.Random(number_)
    file_ = [b"line %d %d\n" % (i, rng.getrandbits(60)) for i in range(lines)]
    out = []

    def add(path, data):
        out.append(b"M 100644 inline %s\ndata %d\n%s\n" % (path, len(data), data))

    for n in range(number_):
        file_[rng.randrange(lines)] = b"changed %d %d\n" % (n, rng.getrandbits(60))
        out.append(b"commit refs/heads/main\ncommitter A <a@b> %d +0000\n" % (1700000000 + n))
        out.append(b"data 2\nc\n")
        add(b"dir/sub/file.txt", b"".join(file_))
        add(b"dir/notes.txt", b"".join(file_[: 5 + n]))
        if n == 0:
            add(b"empty", b"")
            add(b"bin", bytes(range(256)) * 8)
    return b"".join(out)


REPACKS = {
    "ofs": (["--window=10", "--depth=50"], []),
    "ref": (["--window=10", "--depth=50"], ["-c", "repack.usedeltabaseoffset=false"]),
    "whole": (["--window=0"], []),
    "deep": (["--window=250", "--depth=200"], []),
    "depth-4095": (["--window=250", "--depth=4095"], []),
}


@pytest.fixture(scope="module")
def git_packs(tmp_path_factory):
    """`git_packs("ofs")`: (repo, pack, {name: Row}, {name: hint}), made once each.

    Git compresses with level 0, so a payload that tgit compressed again would differ.
    """
    done = {}

    def get(name):
        if name not in done:
            repo = bare(tmp_path_factory.mktemp("git") / "r")
            run_git(
                "--git-dir=.tgit", "fast-import", "--quiet",
                cwd=repo.parent, input=versions_stream(120, 150),
            )
            options, config = REPACKS[name]
            config = [*config, "-c", "pack.compression=0", "-c", "repack.writeBitmaps=false"]
            run_git(*config, "repack", "-adFq", *options, cwd=repo)
            (pack,) = (repo / "objects" / "pack").glob("*.pack")
            listed = run_git("rev-list", "--objects", "--all", cwd=repo).splitlines()
            hints = {
                line[:40].decode(): line[41:].rpartition(b"/")[2] for line in listed
            }
            done[name] = repo, pack, rows_of(repo, pack), hints
        return done[name]

    return get


def test_stream_the_packs_from_git_are_what_these_tests_say(git_packs):
    # Checks the fixtures, not tgit.
    ofs, ref, deep = (git_packs(name)[2] for name in ("ofs", "ref", "deep"))
    assert {row.type for row in ofs.values()} >= {OFS} and deltas(ofs)
    assert REF in {row.type for row in ref.values()}
    assert not deltas(git_packs("whole")[2])
    assert deepest(ofs) <= 50 < deepest(deep)


@pytest.mark.parametrize("name", ["ofs", "ref", "whole"])
def test_stream_copies_the_entries_of_a_pack_as_they_are(
    packing, delta, monkeypatch, tmp_path, git_packs, name
):
    repo, _, source, hints = git_packs(name)
    calls = calls_of_make(monkeypatch, packing, delta)
    data = emit(packing, repo, hints.items())
    ours = judged(tmp_path, data, contents(repo))
    different = [
        oid for oid, row in source.items()
        if (ours[oid].payload, ours[oid].base, ours[oid].size)
        != (row.payload, row.base, row.size)
    ]
    assert different == []
    assert calls == []  # what lies in one pack was compared when the pack was made


@pytest.mark.parametrize("name", ["ofs", "ref"])
def test_stream_without_the_base_the_delta_is_built_again(packing, tmp_path, git_packs, name):
    repo, _, source, hints = git_packs(name)
    everything = contents(repo)
    bases = {row.base for row in source.values()}
    tips = [oid for oid in deltas(source) if oid not in bases]
    for asked in (tips[:1], tips, sorted(source)[::2]):
        expected = {oid: everything[oid] for oid in asked}
        judged(tmp_path, emit(packing, repo, [(o, hints[o]) for o in asked]), expected)


def prefix_chain():
    """L whole, M a delta that gives a part of L, S one that gives a part of M: by size,
    the smallest first, each base sorts after its delta."""
    large = noise(20, 3000)
    middle, little = large[:2000], large[:1000]
    entries = [
        one(large),
        Entry(blob_oid(middle), OFS, make_delta(3000, 2000, copy(0, 2000)), base=0),
        Entry(blob_oid(little), OFS, make_delta(2000, 1000, copy(0, 1000)), base=1),
    ]
    return entries, {blob_oid(x): ("blob", x) for x in (large, middle, little)}


def test_stream_writes_a_base_that_sorts_after_its_delta_first(packing, tmp_path):
    entries, expected = prefix_chain()
    packed(tmp_path / "r", entries)
    for asked in (list(expected), list(expected)[::-1]):
        rows = judged(tmp_path, emit(packing, tmp_path / "r", asked), expected)
        assert [rows[e.oid].depth for e in entries] == [0, 1, 2]


def test_stream_uses_the_delta_of_an_object_that_is_loose_too(packing, tmp_path):
    entries, expected = prefix_chain()
    packed(tmp_path / "r", entries)
    for kind, data in expected.values():  # as they are after a fetch: loose as well
        raw = zlib.compress(b"%s %d\0" % (kind.encode(), len(data)) + data)
        oid = oid_of(kind, data)
        (tmp_path / "r" / "objects" / oid[:2]).mkdir(exist_ok=True)
        (tmp_path / "r" / "objects" / oid[:2] / oid[2:]).write_bytes(raw)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert [rows[e.oid].depth for e in entries] == [0, 1, 2]


def resized(base_length, result_length):
    """A pack with a base and one delta on it, of these lengths."""
    lines = b"".join(b"%015d\n" % i for i in range(max(base_length, result_length) // 16 + 2))
    base, result = lines[:base_length], lines[:result_length]
    if result_length <= base_length:
        instructions = [copy(0, result_length)]
    else:
        extra = result[base_length:]
        instructions = [copy(0, base_length), insert(extra)]
    made = make_delta(base_length, result_length, *instructions)
    entries = [one(base), Entry(blob_oid(result), OFS, made, base=0)]
    return entries, {blob_oid(x): ("blob", x) for x in (base, result)}


@pytest.mark.parametrize(
    "base, result, kept",
    [(900, 1000, True), (1000, 999, True), (900, 1001, False), (1001, 500, False)],
    ids=["at-the-limit", "base-at-the-limit", "result-over", "base-over"],
)
def test_stream_uses_no_delta_with_a_base_or_result_over_max_delta(
    packing, monkeypatch, tmp_path, base, result, kept
):
    monkeypatch.setattr(packing, "MAX_DELTA", 1000)
    entries, expected = resized(base, result)
    packed(tmp_path / "r", entries)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert bool(deltas(rows)) == kept


def test_stream_max_delta_is_4_mib(packing, tmp_path):
    assert packing.MAX_DELTA == 4 * MIB and packing.MAX_DEPTH == 50
    entries, expected = resized(4 * MIB - 10, 4 * MIB + 10)
    packed(tmp_path / "r", entries)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert not deltas(rows)


# --- stream: depth and circles ---------------------------------------------------


@pytest.mark.parametrize("kind", [OFS, REF], ids=["ofs", "ref"])
def test_stream_cuts_a_chain_of_120_at_depth_50(packing, tmp_path, kind):
    entries, expected = chain(120, kind)
    packed(tmp_path / "r", entries)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert deepest(rows) <= 50
    before = {entries[i].oid: entries[i - 1].oid for i in range(1, len(entries))}
    used_again = [oid for oid, base in before.items() if rows[oid].base == base]
    assert len(used_again) >= 100


def test_stream_of_gits_deep_pack_is_never_deeper_than_50(packing, tmp_path, git_packs):
    repo, _, _, hints = git_packs("deep")
    rows = judged(tmp_path, emit(packing, repo, hints.items()), contents(repo))
    assert deepest(rows) <= 50


def test_stream_counts_the_depth_across_two_packs(packing, tmp_path):
    entries, expected = chain(80, OFS)
    first = entries[:41]
    second = [one(expected[entries[40].oid][1])]
    for i, entry in enumerate(entries[41:]):
        second.append(Entry(entry.oid, OFS, entry.data, base=i))
    path = packed(tmp_path / "r", first)
    for extra in count():  # name order: the pack with the lower half first
        filler = b"filler %d\n" % extra
        data, rows = build_pack([*second, one(filler)])
        if f"pack-{data[-20:].hex()}" > path.stem:
            break
    place(tmp_path / "r", data, build_idx(rows, data[-20:]))
    expected[blob_oid(filler)] = ("blob", filler)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert deepest(rows) <= 50


@pytest.mark.parametrize("length", [2, 3])
def test_stream_of_packs_that_lead_in_a_circle(packing, tmp_path, length):
    """Pack i holds object i as a delta on object i+1. Each object could be taken as a
    delta, and then none of them would ever be written."""
    base = noise(30, 4000)
    datas = [base + b"%d\n" % i * (i + 1) for i in range(length)]
    for i, data in enumerate(datas):
        next_ = datas[(i + 1) % length]
        made = make_delta(len(next_), len(data), copy(0, 4000), insert(data[4000:]))
        packed(tmp_path / "r", [one(next_), Entry(blob_oid(data), OFS, made, base=0)])
    expected = {blob_oid(x): ("blob", x) for x in datas}
    result = within(30, lambda: emit(packing, tmp_path / "r", expected))
    judged(tmp_path, result, expected)


def test_stream_stays_within_the_depth_over_many_rounds(packing, monkeypatch, tmp_path):
    monkeypatch.setattr(packing, "MAX_DEPTH", 3)
    everything, data, last = {}, text(31, 120), None
    for round_ in range(3):
        repo = bare(tmp_path / f"round{round_}")
        if last:
            path = repo / "objects" / "pack" / f"pack-{last[-20:].hex()}.pack"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(last)
            run_git("index-pack", str(path), cwd=repo)
        new = []
        for i in range(4):
            data += b"round %d number %d\n" % (round_, i)
            new.append(data)
        everything.update(store(repo, *new))
        last = emit(packing, repo, everything, b"f")
        rows = judged(tmp_path, last, everything)
        assert 1 <= deepest(rows) <= 3, round_


# --- stream: a damaged source ----------------------------------------------------


@pytest.mark.parametrize("damage", ["pack-byte", "index-crc"])
@pytest.mark.parametrize("which", [0, 1, 2], ids=["whole", "delta", "last-delta"])
def test_stream_names_the_pack_with_a_damaged_entry(
    packing, packfile, tmp_path, which, damage
):
    from tgit.repo import TgitError

    entries, expected = prefix_chain()
    data, rows = build_pack(entries)
    name, start, crc = rows[which]
    end = rows[which + 1][1] if which < 2 else len(data) - 20
    if damage == "index-crc":  # the bytes are fine: only the comparison of the CRC can see it
        rows[which] = name, start, crc ^ 1
    idx = build_idx(rows, data[-20:])
    if damage == "pack-byte":
        middle = end - 6
        data = data[:middle] + bytes([data[middle] ^ 1]) + data[middle + 1 :]
    path, _ = place(tmp_path / "r", data, idx)
    with pytest.raises(TgitError) as caught:
        emit(packing, tmp_path / "r", expected)
    assert path.stem in str(caught.value)


def test_stream_names_the_pack_when_a_base_it_needs_is_damaged(packing, packfile, tmp_path):
    from tgit.repo import TgitError

    entries, _ = prefix_chain()
    data, rows = build_pack(entries)
    middle = rows[1][1] - 8  # in the data of the base, which isn't asked for
    path, _ = place(
        tmp_path / "r",
        data[:middle] + bytes([data[middle] ^ 1]) + data[middle + 1 :],
        build_idx(rows, data[-20:]),
    )
    with pytest.raises(TgitError) as caught:
        emit(packing, tmp_path / "r", [entries[2].oid])
    assert path.stem in str(caught.value)


# --- stream: which objects become new deltas -------------------------------------


@pytest.mark.parametrize("name", ["ofs", "ref"])
def test_stream_new_version_becomes_a_delta_of_the_newest_packed_one(
    packing, tmp_path, name
):
    repo = bare(tmp_path / "r")
    versions = [text(40, 200) + b"".join(b"more %d\n" % j for j in range(i)) for i in range(8)]
    old = store(repo, *versions)
    names = "".join(oid + "\n" for oid in old).encode()
    config = REPACKS[name][1]
    prefix = str(repo / "objects" / "pack" / "pack")
    run_git(*config, "pack-objects", "-q", "--window=10", prefix, cwd=repo, input=names)
    run_git("prune-packed", cwd=repo)
    newest = list(old)[-1]
    (new,) = store(repo, versions[-1] + b"the next version\n")
    everything = {**old, new: ("blob", versions[-1] + b"the next version\n")}
    rows = judged(tmp_path, emit(packing, repo, everything, b"file"), everything)
    assert rows[new].base == newest


def test_stream_compares_objects_of_two_packs(packing, tmp_path):
    base = noise(41, 3000)
    packed(tmp_path / "r", [one(base)])
    packed(tmp_path / "r", [one(base + b"tail")])
    expected = {blob_oid(x): ("blob", x) for x in (base, base + b"tail")}
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    # From packs the smallest comes first, so the bigger one is built on it.
    assert rows[blob_oid(base + b"tail")].base == blob_oid(base)


def test_stream_puts_packed_objects_before_loose_ones(packing, tmp_path):
    base = noise(42, 3000)
    packed(tmp_path / "r", [one(base)])
    loose = store(tmp_path / "r", base + b"tail")
    expected = {blob_oid(base): ("blob", base), **loose}
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert rows[blob_oid(base + b"tail")].base == blob_oid(base)


def test_stream_takes_loose_objects_the_largest_first(packing, tmp_path):
    base = noise(43, 3000)
    expected = store(tmp_path / "r", base[:2800], base, base[:2900])
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert deltas(rows) == {blob_oid(base[:2800]), blob_oid(base[:2900])}


def test_stream_sorts_by_hint_before_size(packing, monkeypatch, tmp_path):
    monkeypatch.setattr(packing, "WINDOW", 1)
    a, b = noise(44, 3000), noise(45, 2990)
    families = {b"a.txt": (a, a[:2500]), b"b.txt": (b, b[:2490])}
    expected, asked = {}, []
    for hint, datas in families.items():
        stored = store(tmp_path / "r", *datas)
        expected.update(stored)
        asked += [(oid, hint) for oid in stored]
    rows = judged(tmp_path, emit(packing, tmp_path / "r", asked), expected)
    assert deltas(rows) == {blob_oid(a[:2500]), blob_oid(b[:2490])}


@pytest.mark.parametrize("window, found", [(0, False), (1, False), (2, True)])
def test_stream_compares_with_at_most_window_objects_before(
    packing, monkeypatch, tmp_path, window, found
):
    monkeypatch.setattr(packing, "WINDOW", window)
    a, between = noise(46, 3000), noise(47, 2900)
    expected = store(tmp_path / "r", a, between, a[:2800])  # by size: a, between, a again
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert (blob_oid(a[:2800]) in deltas(rows)) == found


@pytest.mark.parametrize("limit, found", [(3000, False), (6000, True)])
def test_stream_window_holds_at_most_window_bytes(packing, monkeypatch, tmp_path, limit, found):
    monkeypatch.setattr(packing, "WINDOW_BYTES", limit)
    a, between = noise(46, 3000), noise(47, 2900)
    expected = store(tmp_path / "r", a, between, a[:2800])  # by size: a, between, a again
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert (blob_oid(a[:2800]) in deltas(rows)) == found


def test_stream_window_bytes_is_4_mib(packing):
    assert packing.WINDOW_BYTES == 4 * MIB


def test_stream_takes_the_base_that_gives_the_shortest_delta(packing, tmp_path):
    target = noise(48, 3000)
    # By size: far, best, near, target. Neither the first nor the nearest is the best.
    far = target[:2000] + noise(49, 1700)
    best = target + noise(50, 500)
    near = target[:2900] + noise(63, 300)
    expected = store(tmp_path / "r", near, far, target, best)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert rows[blob_oid(target)].base == blob_oid(best)


def test_stream_makes_a_delta_only_if_it_saves_half(packing, tmp_path):
    base = noise(51, 4000)
    little = base[:1200] + noise(52, 2600)  # 30 % is there already
    much = base[:3200] + noise(53, 500)
    expected = store(tmp_path / "r", base, little, much)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert deltas(rows) == {blob_oid(much)}


def test_stream_never_builds_one_kind_on_another(packing, tmp_path):
    same = b"100644 " + b"n" * 300 + b"\0" + noise(54, 20)  # a tree, and as good a blob
    message = b"tree %s\n\n" % (b"0" * 40) + text(70, 40)
    tag = b"object %s\ntype blob\ntag t\n\n" % (b"0" * 40) + text(71, 40)
    expected = {}
    for kind, data in [("tree", same), ("blob", same), ("commit", message),
                       ("blob", message), ("tag", tag), ("blob", tag)]:
        expected.update(store(tmp_path / "r", data, kind=kind))
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert not deltas(rows)


def test_stream_does_not_compare_objects_over_max_delta(
    packing, delta, monkeypatch, tmp_path
):
    monkeypatch.setattr(packing, "MAX_DELTA", 1000)
    calls = calls_of_make(monkeypatch, packing, delta)
    base = noise(55, 1500)
    packed(tmp_path / "r", [one(base[:998])])  # from a pack, so it comes before them all
    expected = {blob_oid(base[:998]): ("blob", base[:998])}
    expected.update(store(tmp_path / "r", base, base[:1001], base[:1000], base[:999]))
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert deltas(rows) == {blob_oid(base[:1000]), blob_oid(base[:999])}
    assert calls, "packing must call delta.make through the module"
    assert all(len(a) <= 1000 and len(b) <= 1000 for a, b in calls)


def test_stream_leaves_the_base_of_a_used_delta_as_it_is(packing, tmp_path):
    """X has a delta Y on it in its pack. A smaller, similar Z of another pack sorts before
    X; if X became a delta of Z, the chain under Y would grow. Y is larger than X, so X
    has not been written already, as Y's base, when its own turn comes."""
    x = noise(56, 3000)
    y = x + b"more" * 25
    z = x[:2900]
    made = make_delta(3000, 3100, copy(0, 3000), insert(b"more" * 25))
    packed(tmp_path / "r", [one(x), Entry(blob_oid(y), OFS, made, base=0)])
    packed(tmp_path / "r", [one(z)])
    expected = {blob_oid(v): ("blob", v) for v in (x, y, z)}
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert rows[blob_oid(x)].base is None
    assert rows[blob_oid(y)].base == blob_oid(x)


def similar(repo, number_):
    base = noise(57, 2000)
    return store(repo, *[base + b"x" * i for i in range(number_)])


def test_stream_compares_nothing_more_after_the_budget(packing, delta, monkeypatch, tmp_path):
    calls = calls_of_make(monkeypatch, packing, delta)
    expected = similar(tmp_path / "r", 8)
    assert len(deltas(judged(tmp_path, emit(packing, tmp_path / "r", expected)))) == 7
    assert calls, "packing must call delta.make through the module"
    calls.clear()
    monkeypatch.setattr(packing, "BUDGET", 1)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert len(calls) <= 1 and len(deltas(rows)) <= 1


def test_stream_uses_packed_deltas_when_the_budget_is_spent(packing, monkeypatch, tmp_path):
    monkeypatch.setattr(packing, "BUDGET", 0)
    entries, expected = prefix_chain()
    packed(tmp_path / "r", entries)
    rows = judged(tmp_path, emit(packing, tmp_path / "r", expected), expected)
    assert len(deltas(rows)) == 2


# --- stream: the same bytes every time -------------------------------------------


def test_stream_of_equal_keys_does_not_depend_on_the_given_order(packing, tmp_path):
    base = noise(58, 2000)  # ten blobs of one kind, hint and size
    expected = store(tmp_path / "r", *[base + b"%d" % i for i in range(10)])
    names = sorted(expected)
    first = emit(packing, tmp_path / "r", names, b"f")
    assert emit(packing, tmp_path / "r", names, b"f") == first
    for seed in range(3):
        random.Random(seed).shuffle(names)
        assert emit(packing, tmp_path / "r", names, b"f") == first
    assert emit(packing, tmp_path / "r", sorted(expected, reverse=True), b"f") == first


def test_stream_of_two_packs_does_not_depend_on_the_given_order(packing, tmp_path):
    base = noise(59, 2000)
    packed(tmp_path / "r", [one(base + b"%d" % i) for i in range(4)])
    packed(tmp_path / "r", [one(base + b"%d" % i) for i in range(2, 8)])
    names = sorted(blob_oid(base + b"%d" % i) for i in range(8))
    assert emit(packing, tmp_path / "r", names) == emit(packing, tmp_path / "r", names[::-1])


SCRIPT = """
import hashlib, sys
from pathlib import Path
from tgit import delta, packing

repo = Path(sys.argv[1])
names = sorted(p.parent.name + p.name for p in repo.glob("objects/??/*"))
data = b"".join(packing.stream(repo, [(o, b"") for o in set(names)]))
base = b"".join(b"%d," % (i % 37) for i in range(3000))
made = delta.make(delta.Base(base), base[50:] + base[:700], 10**6)
print(hashlib.sha1(data).hexdigest(), hashlib.sha1(made).hexdigest())
"""


def test_stream_and_make_give_the_same_bytes_in_another_process(packing, tmp_path):
    similar(tmp_path / "r", 8)
    store(tmp_path / "r", *[noise(i, 500) for i in range(8)])
    results = set()
    for seed in ("1", "2", "3"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        run = subprocess.run(
            [sys.executable, "-c", SCRIPT, str(tmp_path / "r")],
            env=env, capture_output=True, check=True, cwd=tmp_path,
        )
        results.add(run.stdout)
    assert len(results) == 1


# --- stream: size and memory ------------------------------------------------------


def test_stream_pack_of_a_real_history_is_at_most_1_3_times_gits(packing, tmp_path):
    repo = bare(tmp_path / "r")
    run_git("--git-dir=.tgit", "-c", "fastimport.unpackLimit=100000", "fast-import",
            "--quiet", cwd=repo.parent, input=versions_stream(30, 250))
    listed = run_git("rev-list", "--objects", "--all", cwd=repo).splitlines()
    asked = [(line[:40].decode(), line[41:].rpartition(b"/")[2]) for line in listed]
    assert not list((repo / "objects" / "pack").glob("*.pack"))  # all loose
    ours = emit(packing, repo, asked)
    judged(tmp_path, ours, contents(repo))
    run_git("-c", "repack.writeBitmaps=false", "repack", "-adfq", "--window=10",
            "--depth=50", cwd=repo)
    (theirs,) = (repo / "objects" / "pack").glob("*.pack")
    assert len(ours) <= 1.3 * theirs.stat().st_size


def test_stream_holds_far_less_than_all_objects(packing, monkeypatch, tmp_path):
    monkeypatch.setattr(packing, "WINDOW", 0)
    body = noise(60, MIB // 2)
    expected = store(tmp_path / "r", *[b"%03d" % i + body for i in range(60)])  # 30 MiB
    asked = [(oid, b"") for oid in expected]

    def consume():
        total = hashlib.sha1()
        for chunk in packing.stream(tmp_path / "r", asked):
            total.update(chunk)

    assert peak_of(consume) < 8 * MIB


# --- check -----------------------------------------------------------------------


def hexed(checksum):
    return checksum if isinstance(checksum, str) else checksum.hex()


_open = {}


def pack_file(tmp_path, name, data):
    """One open file holding `data`, used again and again: on Windows a new file for each
    of a thousand damaged packs costs far more than checking them."""
    path = tmp_path / name
    file = _open.get(path)
    if file is None:
        file = _open[path] = open(path, "w+b")
    file.seek(0)
    file.truncate()
    file.write(data)
    file.flush()
    file.seek(0)
    return file


@pytest.fixture(autouse=True)
def close_pack_files():
    yield
    while _open:
        _open.popitem()[1].close()


def check_bytes(packing, tmp_path, data):
    entries, checksum = packing.check(pack_file(tmp_path, "tmp_pack_checked", data))
    return list(entries), checksum


def refused(packing, tmp_path, data, why=None):
    """BadPack that names the file, not another exception and not an endless loop."""
    from tgit.packfile import BadPack

    file = pack_file(tmp_path, "tmp_pack_refused", data)
    with pytest.raises(BadPack) as caught:
        within(20, lambda: packing.check(file))
    assert "tmp_pack_refused" in str(caught.value), why


def as_git_sees(rows, data):
    """What `check` must give, by name."""
    return {
        oid: (oid, r.kind, r.size, r.start, r.end, zlib.crc32(data[r.start : r.end]),
              r.depth, r.base)
        for oid, r in rows.items()
    }


@pytest.mark.parametrize("name", [*REPACKS])
def test_check_of_gits_packs_gives_what_verify_pack_says(packing, git_packs, name):
    _, pack, rows, _ = git_packs(name)
    data = pack.read_bytes()
    with open(pack, "rb") as file:
        entries, checksum = packing.check(file)
    assert hexed(checksum) == data[-20:].hex()
    assert len(entries) == len(rows)
    assert {e.oid: tuple(e) for e in entries} == as_git_sees(rows, data)


def backwards(length, kind_of_base=REF):
    """A chain written from its last delta to the whole object: only REF can do that."""
    entries, expected = chain(length, kind_of_base)
    return entries[::-1], expected


def test_check_takes_a_base_that_comes_after_its_delta(packing, tmp_path):
    entries, expected = backwards(5)
    data, _ = build_pack(entries)
    rows = rows_of_bytes(tmp_path, data)
    found, _ = check_bytes(packing, tmp_path, data)
    assert {e.oid: tuple(e) for e in found} == as_git_sees(rows, data)
    assert set(rows) == set(expected) and deepest(rows) == 5


def rows_of_bytes(tmp_path, data):
    """Like `judged`, but for a pack that isn't ours."""
    repo = bare(tmp_path / f"judge{next(_folders)}")
    path = repo / "objects" / "pack" / f"pack-{data[-20:].hex()}.pack"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    run_git("index-pack", str(path), cwd=repo)
    return rows_of(repo, path)


@pytest.mark.parametrize("version", [2, 3])
def test_check_of_a_hand_made_pack_of_every_kind_of_entry(packing, tmp_path, version):
    entries, expected = small()
    data, _ = build_pack(entries, version=version)
    found, checksum = check_bytes(packing, tmp_path, data)
    assert hexed(checksum) == data[-20:].hex()
    assert {e.oid: e.kind for e in found} == {o: kind for o, (kind, _) in expected.items()}
    assert {e.oid: tuple(e) for e in found} == as_git_sees(rows_of_bytes(tmp_path, data), data)


@pytest.mark.parametrize("kind", [OFS, REF], ids=["ofs", "ref"])
def test_check_of_a_chain_of_5000_deltas_has_no_recursion(packing, tmp_path, kind):
    entries, expected = chain(5000, kind)
    data, _ = build_pack(entries)
    found, _ = within(60, lambda: check_bytes(packing, tmp_path, data))
    assert {e.oid: e.depth for e in found} == {e.oid: i for i, e in enumerate(entries)}


def test_check_every_changed_byte_is_bad_pack(packing, tmp_path):
    data, _ = build_pack(small()[0])
    for at in range(len(data)):  # the last 20 are the checksum, which only it can notice
        for flip in (0x01, 0x80) if at % 3 == 0 or at >= len(data) - 40 else (0x41,):
            changed = data[:at] + bytes([data[at] ^ flip]) + data[at + 1 :]
            refused(packing, tmp_path, changed, at)


def test_check_every_changed_byte_under_a_new_checksum_gives_no_other_error(
    packing, tmp_path
):
    from tgit.packfile import BadPack

    data, _ = build_pack(small()[0])
    body = data[:-20]

    def all_positions():
        for at in range(len(body)):
            for flip in (0x01, 0x10, 0x80):
                changed = checksummed(body[:at] + bytes([body[at] ^ flip]) + body[at + 1 :])
                try:
                    found, _ = check_bytes(packing, tmp_path, changed)
                except BadPack:
                    continue
                for e in found:
                    assert e.crc == zlib.crc32(changed[e.start : e.end]), at

    within(120, all_positions)


def test_check_every_cut_is_bad_pack(packing, tmp_path):
    data, _ = build_pack(small()[0])
    for length in range(len(data)):
        refused(packing, tmp_path, data[:length], length)
    for length in range(len(data) - 20):  # cut, and then given a right checksum
        refused(packing, tmp_path, checksummed(data[:length]), length)


@pytest.mark.parametrize("junk", [b"\0", b"junk" * 8])
def test_check_refuses_bytes_after_the_end(packing, tmp_path, junk):
    data, _ = build_pack(small()[0])
    refused(packing, tmp_path, data + junk)
    refused(packing, tmp_path, checksummed(data + junk))
    refused(packing, tmp_path, checksummed(data[:-20] + junk))


@pytest.mark.parametrize("claimed", [1, 6, 8, 2**32 - 1], ids=["1", "6", "8", "huge"])
def test_check_refuses_a_count_that_is_wrong(packing, tmp_path, claimed):
    data, _ = build_pack(small()[0], number=claimed)
    refused(packing, tmp_path, data)


@pytest.mark.parametrize("head", [b"PACX\0\0\0\2", b"PACK\0\0\0\4", b"PACK\0\0\0\1"],
                         ids=["signature", "version-4", "version-1"])
def test_check_refuses_another_signature_or_version(packing, tmp_path, head):
    data, _ = build_pack(small()[0])
    refused(packing, tmp_path, checksummed(head + data[8:-20]))


def test_check_refuses_a_gap_between_entries(packing, tmp_path):
    first, rows = build_pack([one(b"one\n"), one(b"two\n")])
    split = rows[1][1]
    refused(packing, tmp_path, checksummed(first[:split] + b"\0" + first[split:-20]))


BAD_ENTRIES = dict(
    BROKEN,
    **{
        "ofs-into-the-middle-of-an-entry": [
            one(noise(61, 100)), Entry("1" * 40, OFS, appending(b"", b"x"), distance=3)
        ],
    },
)


@pytest.mark.parametrize("entries", BAD_ENTRIES.values(), ids=BAD_ENTRIES.keys())
def test_check_refuses_a_broken_entry(packing, tmp_path, entries):
    data, _ = build_pack(entries)
    refused(packing, tmp_path, data)


@pytest.mark.parametrize("shape", ["chain", "fan"])
def test_check_lets_a_base_go_after_its_last_delta(packing, tmp_path, shape):
    data = noise(62, MIB)
    entries = [one(data)]
    for i in range(50):
        new = data[:-20] + noise(100 + i, 20)
        made = make_delta(MIB, MIB, copy(0, MIB - 20), insert(new[-20:]))
        entries.append(Entry(blob_oid(new), OFS, made, base=i if shape == "chain" else 0))
        if shape == "chain":
            data = new
    pack, _ = build_pack(entries)
    path = tmp_path / "tmp_pack_memory"
    path.write_bytes(pack)
    del pack, entries, data
    with open(path, "rb") as file:
        assert peak_of(lambda: packing.check(file)) < 12 * MIB


# --- index -----------------------------------------------------------------------


def gits_index(tmp_path, pack, version="2"):
    out = tmp_path / f"git{next(_folders)}.idx"
    run_git("index-pack", f"--index-version={version}", "-o", str(out), str(pack), cwd=tmp_path)
    return out.read_bytes()


def our_index(packing, pack):
    with open(pack, "rb") as file:
        return packing.index(*packing.check(file))


@pytest.mark.parametrize("name", ["ofs", "ref", "whole", "deep"])
def test_index_of_gits_packs_equals_gits_byte_for_byte(packing, tmp_path, git_packs, name):
    pack = git_packs(name)[1]
    assert our_index(packing, pack) == gits_index(tmp_path, pack)


@pytest.mark.parametrize("make_pack", ["stream", "small", "reversed-chain", "empty"])
def test_index_of_other_packs_equals_gits_byte_for_byte(packing, tmp_path, make_pack):
    if make_pack == "stream":
        expected = every_kind(tmp_path / "r")
        data = emit(packing, tmp_path / "r", expected)
    elif make_pack == "empty":
        data = checksummed(struct.pack(">4sII", b"PACK", 2, 0))
    else:
        entries = small()[0] if make_pack == "small" else backwards(5)[0]
        data, _ = build_pack(entries)
    path = tmp_path / "p.pack"
    path.write_bytes(data)
    assert our_index(packing, path) == gits_index(tmp_path, path)


def wide_index(rows, pack_checksum, limit=0x7FFFFFFF):
    """The index of version 2: positions over `limit` go into a table of 8 bytes each."""
    rows = sorted(rows)
    firsts = [int(oid[:2], 16) for oid, _, _ in rows]
    body = b"\xfftOc\0\0\0\2"
    body += b"".join(struct.pack(">I", sum(f <= i for f in firsts)) for i in range(256))
    body += b"".join(bytes.fromhex(oid) for oid, _, _ in rows)
    body += b"".join(struct.pack(">I", crc) for _, _, crc in rows)
    wide = []
    for _, offset, _ in rows:
        if offset > limit:
            body += struct.pack(">I", 0x80000000 | len(wide))
            wide.append(struct.pack(">Q", offset))
        else:
            body += struct.pack(">I", offset)
    return checksummed(body + b"".join(wide) + pack_checksum)


def test_index_the_hand_made_wide_index_is_as_git_makes_it(tmp_path):
    # Checks the helper above, not tgit.
    data, rows = build_pack(small()[0])
    path = tmp_path / "p.pack"
    path.write_bytes(data)
    assert wide_index(rows, data[-20:], 0x40) == gits_index(tmp_path, path, "2,0x40")


def test_index_writes_64_bit_positions_from_2_gib_on(packing, tmp_path):
    tiny, _ = build_pack([one(b"x")])
    _, sample = check_bytes(packing, tmp_path, tiny)
    raw = hashlib.sha1(b"a pack").digest()
    checksum = raw.hex() if isinstance(sample, str) else raw
    positions = [12, 0x7FFFFFFF, 0x80000000, 0x80000001, 2**32 + 5, 2**40]
    entries, rows = [], []
    for i, start in enumerate(positions):
        oid, crc = hashlib.sha1(b"%d" % i).hexdigest(), 1000 + i
        entries.append(packing.Entry(oid, "blob", 1, start, start + 10, crc, 0, None))
        rows.append((oid, start, crc))
    assert packing.index(entries, checksum) == wide_index(rows, raw)


# --- keep ------------------------------------------------------------------------


def ready(packing, repo, number_=5):
    """A checked temporary pack in `repo`: (temp, entries, checksum, bytes, {name: ..})."""
    expected = similar(repo, number_)
    data = emit(packing, repo, expected)
    folder = repo / "objects" / "pack"
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / "tmp_pack_test"
    temp.write_bytes(data)
    with open(temp, "rb") as file:
        entries, checksum = packing.check(file)
    return temp, entries, checksum, data, expected


def names_in(folder):
    return sorted(p.name for p in folder.iterdir())


def assert_in_place(packing, tmp_path, repo, data, path):
    """The pack holds `data`, has Git's index, and a name of 40 hex digits that isn't its
    checksum: no name is ever used twice."""
    from tgit import packfile

    path = Path(path)
    assert path.parent == repo / "objects" / "pack"
    assert re.fullmatch(r"pack-[0-9a-f]{40}\.pack", path.name), path.name
    assert path.stem != f"pack-{data[-20:].hex()}"
    assert path.read_bytes() == data
    assert path.with_suffix(".idx").read_bytes() == gits_index(tmp_path, path)
    (pack,) = [p for p in packfile.look_again(repo) if p.path.name == path.name]
    return pack


def test_keep_puts_pack_and_index_under_a_fresh_name(packing, tmp_path):
    repo = tmp_path / "r"
    temp, entries, checksum, data, expected = ready(packing, repo)
    path = packing.keep(repo, temp, entries, checksum)
    pack = assert_in_place(packing, tmp_path, repo, data, path)
    assert names_in(temp.parent) == sorted([pack.path.name, pack.path.stem + ".idx"])
    assert {oid: pack.read(oid) for oid in pack.oids()} == expected


def test_keep_twice_with_the_same_bytes_gives_two_packs(packing, tmp_path):
    repo = bare(tmp_path / "r")
    temp, entries, checksum, data, expected = ready(packing, repo)
    first = Path(packing.keep(repo, temp, entries, checksum))
    temp.write_bytes(data)
    second = Path(packing.keep(repo, temp, entries, checksum))
    assert first.name != second.name
    for path in (first, second):
        pack = assert_in_place(packing, tmp_path, repo, data, path)
        assert {oid: pack.read(oid) for oid in pack.oids()} == expected
        run_git("verify-pack", str(path.with_suffix(".idx")), cwd=repo)
    assert len(names_in(temp.parent)) == 4
    run_git("fsck", "--full", "--strict", cwd=repo)
    run_git("repack", "-a", "-d", "-q", cwd=repo)  # Git takes such packs
    for oid, (kind, content) in expected.items():  # no branch reaches them: now loose or not
        if run_git("cat-file", "-e", oid, cwd=repo, check=False).returncode == 0:
            assert run_git("cat-file", kind, oid, cwd=repo) == content


def test_keep_git_keeps_every_object_of_our_pack_when_it_repacks(packing, tmp_path):
    repo = bare(tmp_path / "r")
    temp, entries, checksum, data, expected = ready(packing, repo)
    packing.keep(repo, temp, entries, checksum)
    for oid in expected:  # without the loose copies, only our pack has them
        loose = repo / "objects" / oid[:2] / oid[2:]
        writable(loose)
        loose.unlink()
    tree = "".join(f"100644 blob {oid}\tf{n}\n" for n, oid in enumerate(expected)).encode()
    tree = run_git("mktree", cwd=repo, input=tree).strip().decode()
    commit = run_git("commit-tree", tree, "-m", "all", cwd=repo).strip().decode()
    run_git("update-ref", "refs/heads/main", commit, cwd=repo)
    run_git("repack", "-a", "-d", "-q", cwd=repo)
    run_git("fsck", "--full", "--strict", cwd=repo)
    for oid, (kind, content) in expected.items():
        assert run_git("cat-file", kind, oid, cwd=repo) == content


def test_keep_forces_both_to_disk_and_renames_the_pack_first(packing, monkeypatch, tmp_path):
    repo = tmp_path / "r"
    temp, entries, checksum, data, _ = ready(packing, repo)
    real_fsync, real_replace, real_rename = os.fsync, os.replace, os.rename
    synced, renamed = set(), []

    def fsync(fd):
        real_fsync(fd)
        status = os.fstat(fd)
        synced.add((status.st_ino, status.st_size))

    def moving(real):
        def move(source, target, *args, **kwargs):
            target_ = Path(os.fspath(target))
            if target_.suffix in (".pack", ".idx"):
                status = os.stat(source)
                assert (status.st_ino, status.st_size) in synced, f"{target_.name} not synced"
                if target_.suffix == ".idx":
                    assert target_.with_suffix(".pack").exists(), "index before its pack"
                    assert Path(source).name.startswith("tmp_idx_")
                    assert Path(source).parent == target_.parent
                renamed.append(target_.suffix)
            return real(source, target, *args, **kwargs)

        return move

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", moving(real_replace))
    monkeypatch.setattr(os, "rename", moving(real_rename))
    packing.keep(repo, temp, entries, checksum)
    assert renamed == [".pack", ".idx"]


@pytest.mark.parametrize("name", ["checksum", "earlier keep"])
def test_keep_touches_no_pack_that_is_there(packing, tmp_path, name):
    """Also not one of the same bytes, and also not while somebody reads it."""
    repo = tmp_path / "r"
    temp, entries, checksum, data, _ = ready(packing, repo)
    if name == "checksum":  # as Git names it
        old = temp.parent / f"pack-{data[-20:].hex()}.pack"
        old.write_bytes(b"something else")
        old.with_suffix(".idx").write_bytes(b"its index")
    else:
        old = Path(packing.keep(repo, temp, entries, checksum))
        temp.write_bytes(data)
    files = [old, old.with_suffix(".idx")]
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in files]
    with open(old, "rb"), open(old.with_suffix(".idx"), "rb"):
        new = Path(packing.keep(repo, temp, entries, checksum))
    assert new.name != old.name and new.read_bytes() == data
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in files] == before
    assert not [n for n in names_in(temp.parent) if n.startswith("tmp_")]

HOLD = b"held by tgit gc\n"


@pytest.mark.parametrize("hold", [False, True])
def test_keep_with_hold_leaves_a_keep_that_was_there_before_the_pack(
    packing, monkeypatch, tmp_path, hold
):
    repo = tmp_path / "r"
    temp, entries, checksum, data, _ = ready(packing, repo)
    real_replace, seen = os.replace, []

    def replace(source, target, *args, **kwargs):
        if Path(os.fspath(target)).suffix == ".pack":
            keep = Path(os.fspath(target)).with_suffix(".keep")
            seen.append(keep.read_bytes() if keep.exists() else None)
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    path = Path(packing.keep(repo, temp, entries, checksum, hold=hold))
    assert seen == [HOLD if hold else None]
    files = [path.name, path.stem + ".idx"] + ([path.stem + ".keep"] if hold else [])
    assert names_in(temp.parent) == sorted(files)
    if hold:
        assert path.with_suffix(".keep").read_bytes() == HOLD


@pytest.mark.parametrize("when, suffix", [
    ("before", ".pack"), ("after", ".pack"), ("before", ".idx"), ("after", ".idx"),
])
def test_keep_with_hold_interrupted_around_a_rename(packing, monkeypatch, tmp_path, when, suffix):
    """Before the index is in place nothing stays; after that the pack does, without .keep."""
    from tgit import packfile

    repo = tmp_path / "r"
    temp, entries, checksum, _, expected = ready(packing, repo)
    real_replace = os.replace

    def replace(source, target, *args, **kwargs):
        here = Path(os.fspath(target)).suffix == suffix
        if here and when == "before":
            raise KeyboardInterrupt("stopped here")
        real_replace(source, target, *args, **kwargs)
        if here:
            raise KeyboardInterrupt("stopped here")

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(KeyboardInterrupt):
        packing.keep(repo, temp, entries, checksum, hold=True)
    left = [n for n in names_in(temp.parent) if n != temp.name]
    if (when, suffix) != ("after", ".idx"):
        assert left == []
        return
    (pack,) = packfile.look_again(repo)
    assert left == sorted([pack.path.name, pack.path.stem + ".idx"])
    assert {oid: pack.read(oid) for oid in pack.oids()} == expected
