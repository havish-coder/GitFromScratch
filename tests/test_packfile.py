"""M5b section 3: reading packs. Git makes the packs; hand-made ones cover what Git never writes."""

import gc
import hashlib
import importlib
import os
import random
import shutil
import stat
import struct
import threading
import tracemalloc
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import count

import pytest

from conftest import run_git

COMMIT, TREE, BLOB, TAG, OFS, REF = 1, 2, 3, 4, 6, 7
KINDS = {"commit": COMMIT, "tree": TREE, "blob": BLOB, "tag": TAG}


@pytest.fixture
def packfile():
    import tgit.packfile

    return tgit.packfile


# --- packs made by hand --------------------------------------------------------


def oid_of(kind, data):
    return hashlib.sha1(b"%s %d\0" % (kind.encode(), len(data)) + data).hexdigest()


def blob_oid(data):
    return oid_of("blob", data)


@dataclass
class Entry:
    oid: str
    type: int
    data: bytes  # what gets compressed: the content, or the delta
    base: object = None  # OFS: number of the entry in the list. REF: the name
    size: int = None  # what the header claims, if not the truth
    distance: int = None  # OFS: a distance given by hand
    packed: bytes = None  # the compressed bytes given by hand


def whole(kind, data):
    return Entry(oid_of(kind, data), KINDS[kind], data)


def entry_header(kind, size):
    out = [kind << 4 | size & 15]
    size >>= 4
    while size:
        out[-1] |= 128
        out.append(size & 127)
        size >>= 7
    return bytes(out)


def ofs_distance(distance):
    out = [distance & 127]
    distance >>= 7
    while distance:
        distance -= 1
        out.append(128 | distance & 127)
        distance >>= 7
    return bytes(reversed(out))


def build_pack(entries, version=2, number=None):
    """(the bytes of the pack, [(name, offset, crc)])."""
    out = bytearray(struct.pack(">4sII", b"PACK", version, number or len(entries)))
    rows, offsets = [], []
    for e in entries:
        start = len(out)
        offsets.append(start)
        raw = entry_header(e.type, len(e.data) if e.size is None else e.size)
        if e.type == OFS:
            distance = start - offsets[e.base] if e.distance is None else e.distance
            raw += ofs_distance(distance)
        elif e.type == REF:
            raw += bytes.fromhex(e.base)
        raw += zlib.compress(e.data) if e.packed is None else e.packed
        out += raw
        rows.append((e.oid, start, zlib.crc32(raw)))
    return bytes(out) + hashlib.sha1(out).digest(), rows


def checksummed(body):
    return body + hashlib.sha1(body).digest()


def build_idx(rows, pack_checksum):
    rows = sorted(rows)
    firsts = [int(oid[:2], 16) for oid, _, _ in rows]
    body = b"\xfftOc" + struct.pack(">I", 2)
    body += b"".join(struct.pack(">I", sum(f <= i for f in firsts)) for i in range(256))
    body += b"".join(bytes.fromhex(oid) for oid, _, _ in rows)
    body += b"".join(struct.pack(">I", crc) for _, _, crc in rows)
    body += b"".join(struct.pack(">I", offset) for _, offset, _ in rows)
    return checksummed(body + pack_checksum)


def place(repo, pack, idx):
    """Put both files where a repo keeps them; the paths of the pack and the index."""
    folder = repo / "objects" / "pack"
    folder.mkdir(parents=True, exist_ok=True)
    name = folder / f"pack-{pack[-20:].hex()}"
    paths = name.with_suffix(".pack"), name.with_suffix(".idx")
    paths[0].write_bytes(pack)
    paths[1].write_bytes(idx)
    return paths


def made(repo, entries, **options):
    pack, rows = build_pack(entries, **options)
    return place(repo, pack, build_idx(rows, pack[-20:]))


def number(n):
    out = bytearray()
    while n > 127:
        out.append(128 | n & 127)
        n >>= 7
    return bytes(out + bytes([n]))


def appending(base, extra):
    """A delta that gives base + extra, for a base under 65536 bytes."""
    head = number(len(base)) + number(len(base) + len(extra))
    copy = b"\xb0" + struct.pack("<H", len(base)) if base else b""
    return head + copy + bytes([len(extra)]) + extra


def small():
    """A few objects of every sort of entry: (entries, {name: (kind, content)})."""
    a = b"".join(b"line %d\n" % i for i in range(20))
    b = a + b"more\n"
    c = b + b"end\n"
    commit = b"tree %s\n\nmessage\n" % (b"0" * 40)
    tag = b"object %s\ntype blob\n" % blob_oid(a).encode()
    tag2 = tag + b"again\n"
    entries = [
        whole("blob", a),
        Entry(blob_oid(b), OFS, appending(a, b"more\n"), base=0),
        Entry(blob_oid(c), REF, appending(b, b"end\n"), base=blob_oid(b)),
        whole("blob", b""),
        whole("commit", commit),
        whole("tag", tag),
        Entry(oid_of("tag", tag2), OFS, appending(tag, b"again\n"), base=5),
    ]
    expected = {blob_oid(x): ("blob", x) for x in (a, b, c, b"")}
    expected[oid_of("commit", commit)] = ("commit", commit)
    expected[oid_of("tag", tag)] = ("tag", tag)
    expected[oid_of("tag", tag2)] = ("tag", tag2)
    return entries, expected


def chain(length, kind):
    """A whole blob and `length` deltas, each on the one before."""
    data = b"start\n"
    entries, expected = [whole("blob", data)], {blob_oid(data): ("blob", data)}
    for i in range(length):
        delta = appending(data, b"%d." % (i % 10))
        data += b"%d." % (i % 10)
        base = i if kind == OFS else entries[i].oid
        entries.append(Entry(blob_oid(data), kind, delta, base=base))
        expected[blob_oid(data)] = ("blob", data)
    return entries, expected


def bare(folder, git=run_git):
    folder.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", ".tgit", cwd=folder)
    return folder / ".tgit"


def writable(path):
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)  # Git's packs are read-only on Windows


_clock = count(1)


def rewrite(path, data, idx):
    """Change a file, and give the index a new time so that no Pack is kept from before."""
    path.write_bytes(data)
    stamp = 10**18 + next(_clock) * 10**9
    os.utime(idx, ns=(stamp, stamp))


def within(seconds, action):
    """Run `action` in a thread, so that an endless loop fails instead of hanging."""
    result = []

    def run():
        try:
            result.append((True, action()))
        except BaseException as e:
            result.append((False, e))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "did not finish"
    good, value = result[0]
    if not good:
        raise value
    return value


def peak_of(action):
    gc.collect()
    tracemalloc.start()
    try:
        action()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def only_pack(packfile, repo):
    (pack,) = packfile.look_again(repo)
    return pack


# --- packs made by Git ---------------------------------------------------------

REPACK = {
    "default": ["--depth=50", "--window=10"],
    "deep": ["--depth=200", "--window=250"],
    "ref": ["--depth=50", "--window=10"],
    "whole": ["--window=0"],
}


def history():
    """A fast-import stream: many versions of one file, odd blobs, two big ones, a tag."""
    rng = random.Random(5)
    lines = [b"line %d %d\n" % (i, rng.getrandbits(60)) for i in range(600)]
    big = rng.randbytes(5 << 20)
    out = []

    def file(path, data):
        out.append(b"M 100644 inline %s\ndata %d\n%s\n" % (path, len(data), data))

    for n in range(260):
        lines[rng.randrange(600)] = b"changed %d %d\n" % (n, rng.getrandbits(60))
        out.append(b"commit refs/heads/main\ncommitter Ada <a@b> %d +0000\n" % (1700000000 + n))
        out.append(b"data 2\nc\n")
        file(b"dir/sub/file.txt", b"".join(lines))
        if n == 0:
            file(b"empty", b"")
            file(b"big", big)
        if n == 1:
            file(b"big", big[:100] + b"X" + big[100:])
    out.append(b"tag v1\nfrom refs/heads/main\ntagger Ada <a@b> 1700000000 +0000\n")
    out.append(b"data 4\ntag\n\n")
    return b"".join(out)


@dataclass
class Made:
    repo: object
    pack: object
    idx: object
    offsets: dict  # name -> position, from `git show-index`
    listing: list  # the lines of `git verify-pack -v` for objects


def described(repo):
    (pack,) = (repo / "objects" / "pack").glob("*.pack")
    idx = pack.with_suffix(".idx")
    shown = run_git("show-index", cwd=repo, input=idx.read_bytes()).split(b"\n")
    offsets = {line.split()[1].decode(): int(line.split()[0]) for line in shown if line}
    lines = run_git("verify-pack", "-v", str(idx), cwd=repo).decode().splitlines()
    split = [line.split() for line in lines]
    listing = [f for f in split if len(f) > 4 and len(f[0]) == 40]
    return Made(repo, pack, idx, offsets, listing)


@pytest.fixture(scope="module")
def git_packs(tmp_path_factory):
    """`git_packs("deep")`: that pack of the same history, made once."""
    root = tmp_path_factory.mktemp("packs")
    source = bare(root / "source")
    run_git("--git-dir=.tgit", "fast-import", "--quiet", cwd=source.parent, input=history())
    done = {}

    def get(name):
        if name in done:
            return done[name]
        repo = root / name / ".tgit"
        if name == "offsets64":
            shutil.copytree(get("default").repo, repo)
            (pack,) = (repo / "objects" / "pack").glob("*.pack")
            for suffix in (".idx", ".rev"):
                if pack.with_suffix(suffix).exists():
                    writable(pack.with_suffix(suffix))
                    pack.with_suffix(suffix).unlink()
            run_git("index-pack", "--index-version=2,0x40", str(pack), cwd=repo)
        else:
            shutil.copytree(source, repo)
            config = ["-c", "repack.writeBitmaps=false"]
            if name == "ref":
                config += ["-c", "repack.usedeltabaseoffset=false"]
            run_git(*config, "repack", "-adfq", *REPACK[name], cwd=repo)
        done[name] = described(repo)
        return done[name]

    return get


@pytest.fixture(scope="module")
def git_objects(git_packs):
    """{name: (kind, content)} from `git cat-file`."""
    made_ = git_packs("default")
    names = "".join(oid + "\n" for oid in made_.offsets).encode()
    out = run_git("cat-file", "--batch", cwd=made_.repo, input=names)
    objects, at = {}, 0
    while at < len(out):
        end = out.index(b"\n", at)
        oid, kind, size = out[at:end].split()
        objects[oid.decode()] = (kind.decode(), out[end + 1 : end + 1 + int(size)])
        at = end + int(size) + 2
    return objects


VARIANTS = ["default", "deep", "ref", "whole", "offsets64"]


def entry_types(made_):
    data = made_.pack.read_bytes()
    return {(data[offset] >> 4) & 7 for offset in made_.offsets.values()}


def depths(made_):
    """name -> length of its chain."""
    return {f[0]: int(f[5]) if len(f) > 5 else 0 for f in made_.listing}


def test_the_packs_from_git_are_what_these_tests_say(git_packs, git_objects):
    # Checks the fixtures, not tgit.
    default = git_packs("default")
    listed = run_git("rev-list", "--objects", "--all", "--no-object-names", cwd=default.repo)
    assert set(listed.decode().split()) == set(git_objects) == set(default.offsets)
    assert {kind for kind, _ in git_objects.values()} == {"commit", "tree", "blob", "tag"}
    assert ("blob", b"") in git_objects.values()
    assert max(depths(git_packs("deep")).values()) >= 150
    assert OFS in entry_types(default) and REF not in entry_types(default)
    ref = git_packs("ref")
    assert REF in entry_types(ref) and OFS not in entry_types(ref)
    assert not entry_types(git_packs("whole")) & {OFS, REF}
    big = [oid for oid, (_, content) in git_objects.items() if len(content) > 4 << 20]
    assert len(big) == 2 and max(depths(default)[oid] for oid in big) >= 1
    wide = git_packs("offsets64")
    table = len(wide.idx.read_bytes()) - 1072 - 28 * len(wide.offsets)
    assert table > 0 and table % 8 == 0


@pytest.mark.parametrize("name", VARIANTS)
def test_read_gives_what_cat_file_gives(packfile, git_packs, git_objects, name):
    pack = only_pack(packfile, git_packs(name).repo)
    wrong = [oid for oid, expected in git_objects.items() if pack.read(oid) != expected]
    assert wrong == []


@pytest.mark.parametrize("name", VARIANTS)
def test_size_gives_what_cat_file_gives(packfile, git_packs, git_objects, name):
    pack = only_pack(packfile, git_packs(name).repo)
    wrong = [o for o, (kind, data) in git_objects.items() if pack.size(o) != (kind, len(data))]
    assert wrong == []


@pytest.mark.parametrize("name", VARIANTS)
def test_names_count_and_positions_match_git(packfile, git_packs, name):
    made_ = git_packs(name)
    pack = only_pack(packfile, made_.repo)
    assert pack.path == made_.pack
    assert pack.count == len(made_.offsets)
    assert list(pack.oids()) == sorted(made_.offsets)
    assert {oid: pack.find(oid) for oid in made_.offsets} == made_.offsets


def changed_end(oid):
    return oid[:-1] + ("0" if oid[-1] != "0" else "1")


def test_find_of_a_name_that_is_not_there_is_none(packfile, git_packs):
    made_ = git_packs("default")
    pack = only_pack(packfile, made_.repo)
    absent = ["0" * 40, "f" * 40] + [changed_end(oid) for oid in sorted(made_.offsets)[::50]]
    assert not set(absent) & set(made_.offsets)
    assert [pack.find(oid) for oid in absent] == [None] * len(absent)


def test_starting_with_every_length_of_prefix(packfile, git_packs):
    made_ = git_packs("default")
    pack = only_pack(packfile, made_.repo)
    names = sorted(made_.offsets)
    prefixes = {name[:n] for name in [*names[::97], names[0], names[-1]] for n in range(41)}
    prefixes |= {"%x" % i for i in range(16)} | {"%02x" % i for i in range(256)}
    prefixes |= {"0" * 40, "f" * 40, "0" * 7, "f" * 7, changed_end(names[5])}
    for prefix in sorted(prefixes):
        expected = [name for name in names if name.startswith(prefix)]
        assert list(pack.starting_with(prefix)) == expected, prefix


# --- hand-made packs that Git accepts ------------------------------------------


@pytest.mark.parametrize("version", [2, 3])
def test_git_accepts_our_hand_made_pack_and_makes_the_same_index(tmp_path, git, version):
    # Checks the builder of this file, not tgit.
    repo = bare(tmp_path / "r")
    entries, expected = small()
    pack, idx = made(repo, entries, version=version)
    git("index-pack", "--index-version=2", "-o", str(tmp_path / "git.idx"), str(pack), cwd=repo)
    assert (tmp_path / "git.idx").read_bytes() == idx.read_bytes()
    git("verify-pack", str(idx), cwd=repo)
    for oid, (kind, data) in expected.items():
        assert git("cat-file", kind, oid, cwd=repo) == data


@pytest.mark.parametrize("version", [2, 3])
def test_pack_of_version_2_and_3_is_read_with_both_kinds_of_delta(packfile, tmp_path, version):
    entries, expected = small()
    made(tmp_path, entries, version=version)
    pack = only_pack(packfile, tmp_path)
    assert {oid: pack.read(oid) for oid in pack.oids()} == expected
    for oid, (kind, data) in expected.items():
        assert pack.size(oid) == (kind, len(data))


@pytest.mark.parametrize("kind", [OFS, REF], ids=["ofs", "ref"])
def test_a_chain_of_5000_deltas_is_read_without_recursion(packfile, tmp_path, kind):
    entries, expected = chain(5000, kind)
    made(tmp_path, entries)
    pack = only_pack(packfile, tmp_path)
    for oid in (entries[-1].oid, entries[2500].oid, entries[1].oid):
        assert pack.read(oid) == expected[oid]
        assert pack.size(oid) == ("blob", len(expected[oid][1]))


def test_git_accepts_the_long_chain(tmp_path, git):
    repo = bare(tmp_path / "r")
    entries, expected = chain(5000, OFS)
    _, idx = made(repo, entries)
    git("verify-pack", str(idx), cwd=repo)
    last = entries[-1].oid
    assert git("cat-file", "blob", last, cwd=repo) == expected[last][1]


# --- known() and look_again() ---------------------------------------------------


def test_no_pack_folder_means_no_packs(packfile, tmp_path):
    (tmp_path / "objects").mkdir()
    assert packfile.look_again(tmp_path) == ()
    assert packfile.known(tmp_path) == ()


def test_an_empty_pack_folder_means_no_packs(packfile, tmp_path):
    (tmp_path / "objects" / "pack").mkdir(parents=True)
    assert packfile.look_again(tmp_path) == ()


def test_known_remembers_and_look_again_sees_a_new_pack(packfile, tmp_path):
    (tmp_path / "objects" / "pack").mkdir(parents=True)
    assert packfile.known(tmp_path) == ()
    made(tmp_path, small()[0])
    assert packfile.known(tmp_path) == ()
    (pack,) = packfile.look_again(tmp_path)
    assert packfile.known(tmp_path) == (pack,)


def test_known_reads_the_folder_the_first_time(packfile, tmp_path):
    paths = made(tmp_path, small()[0])
    assert [p.path for p in packfile.known(tmp_path)] == [paths[0]]


def test_two_packs_are_both_known(packfile, tmp_path):
    first = made(tmp_path, small()[0])
    second = made(tmp_path, chain(3, OFS)[0])
    assert sorted(p.path for p in packfile.look_again(tmp_path)) == sorted([first[0], second[0]])


@pytest.mark.parametrize("missing", [0, 1], ids=["index-without-pack", "pack-without-index"])
def test_half_a_pack_is_left_out_silently(packfile, tmp_path, missing):
    kept = made(tmp_path, chain(3, OFS)[0])
    made(tmp_path, small()[0])[missing].unlink()
    assert [p.path for p in packfile.look_again(tmp_path)] == [kept[0]]


def test_other_files_in_the_pack_folder_are_left_alone(packfile, tmp_path):
    pack, _ = made(tmp_path, small()[0])
    for name in (pack.with_suffix(".keep"), pack.with_suffix(".rev"), pack.parent / "tmp_pack_x"):
        name.write_bytes(b"junk")
    assert [p.path for p in packfile.look_again(tmp_path)] == [pack]


def test_a_pack_that_was_deleted_is_gone_after_looking_again(packfile, tmp_path):
    pack, idx = made(tmp_path, small()[0])
    assert len(packfile.look_again(tmp_path)) == 1
    pack.unlink()
    idx.unlink()
    assert packfile.look_again(tmp_path) == ()
    assert packfile.known(tmp_path) == ()


def test_the_same_index_keeps_the_same_pack_object(packfile, tmp_path):
    made(tmp_path, small()[0])
    first = only_pack(packfile, tmp_path)
    assert only_pack(packfile, tmp_path) is first
    assert packfile.known(tmp_path)[0] is first


def test_an_index_with_a_new_time_gives_a_new_pack_object(packfile, tmp_path):
    _, idx = made(tmp_path, small()[0])
    first = only_pack(packfile, tmp_path)
    os.utime(idx, ns=(10**18, 10**18))
    assert only_pack(packfile, tmp_path) is not first


def test_the_indexes_of_at_most_64_repos_are_kept(packfile, tmp_path):
    entries, _ = small()
    repos = [tmp_path / str(i) for i in range(70)]
    for repo in repos:
        made(repo, entries)
    first = only_pack(packfile, repos[0])
    for repo in repos[1:]:
        packfile.look_again(repo)
    assert packfile.known(repos[0])[0] is not first


# --- a damaged index -----------------------------------------------------------


def open_and_read(packfile, repo):
    for pack in packfile.look_again(repo):
        for oid in pack.oids():
            pack.read(oid)


def refused(packfile, repo, stem):
    with pytest.raises(packfile.BadPack) as caught:
        open_and_read(packfile, repo)
    assert stem in str(caught.value)


def with_bytes(data, at, new):
    return data[:at] + new + data[at + len(new) :]


# Each gets an index without its own checksum and returns a whole index file.
INDEX_DAMAGE = {
    "signature": lambda b: checksummed(with_bytes(b, 0, b"\xfftOx")),
    "version-3": lambda b: checksummed(with_bytes(b, 4, struct.pack(">I", 3))),
    "falling-counters": lambda b: checksummed(with_bytes(b, 8, struct.pack(">I", 1000))),
    "extra-bytes": lambda b: checksummed(b + bytes(3)),
    "one-object-too-many": lambda b: checksummed(
        with_bytes(b, 8 + 255 * 4, struct.pack(">I", 8))
    ),
    "another-pack-checksum": lambda b: checksummed(b[:-20] + bytes(20)),
    "wrong-own-checksum": lambda b: b + bytes(20),
}


@pytest.mark.parametrize("damage", INDEX_DAMAGE.values(), ids=INDEX_DAMAGE.keys())
def test_an_index_that_fails_a_check_is_bad_pack_naming_the_file(packfile, tmp_path, damage):
    pack, rows = build_pack(small()[0])
    pack_path, _ = place(tmp_path, pack, damage(build_idx(rows, pack[-20:])[:-20]))
    refused(packfile, tmp_path, pack_path.stem)


def test_bad_pack_is_a_tgit_error_and_vanished_is_not(packfile):
    from tgit.repo import TgitError

    assert issubclass(packfile.BadPack, TgitError)
    assert not issubclass(packfile.Vanished, TgitError)


def test_an_index_of_version_1_is_refused(packfile, tmp_path, git):
    repo = bare(tmp_path / "r")
    pack, idx = made(repo, small()[0])
    git("index-pack", "--index-version=1", "-o", str(tmp_path / "one.idx"), str(pack), cwd=repo)
    idx.write_bytes((tmp_path / "one.idx").read_bytes())
    assert not idx.read_bytes().startswith(b"\xfftOc")
    refused(packfile, repo, pack.stem)


def test_a_pack_with_another_number_of_objects_is_refused(packfile, tmp_path):
    pack, _ = made(tmp_path, small()[0], number=8)
    refused(packfile, tmp_path, pack.stem)


def positions(idx):
    """Every place in an index, but only every 7th byte of the 1024 bytes of counters."""
    return [at for at in range(len(idx)) if at < 8 or at >= 1032 or at % 7 == 0]


def test_every_changed_byte_of_the_index_is_bad_pack(packfile, tmp_path, monkeypatch):
    monkeypatch.setattr(packfile, "CACHE", 0)
    pack, idx = made(tmp_path, small()[0])
    good = idx.read_bytes()
    accepted = []
    for at in positions(good):
        rewrite(idx, with_bytes(good, at, bytes([good[at] ^ 0x41])), idx)
        try:
            packfile.look_again(tmp_path)
            accepted.append(at)
        except packfile.BadPack as e:
            assert pack.stem in str(e), at
    assert accepted == []


def test_every_cut_of_the_index_is_bad_pack(packfile, tmp_path):
    pack, idx = made(tmp_path, small()[0])
    good = idx.read_bytes()
    accepted = []
    for length in positions(good):
        rewrite(idx, good[:length], idx)
        try:
            packfile.look_again(tmp_path)
            accepted.append(length)
        except packfile.BadPack as e:
            assert pack.stem in str(e), length
    assert accepted == []


# --- a damaged pack ------------------------------------------------------------


def test_every_cut_of_the_pack_is_bad_pack(packfile, tmp_path, monkeypatch):
    monkeypatch.setattr(packfile, "CACHE", 0)
    pack, idx = made(tmp_path, small()[0])
    good = pack.read_bytes()
    accepted = []
    for length in range(len(good)):
        rewrite(pack, good[:length], idx)
        try:
            open_and_read(packfile, tmp_path)
            accepted.append(length)
        except packfile.BadPack as e:
            assert pack.stem in str(e), length
    assert accepted == []


def test_no_changed_byte_of_the_pack_passes_as_another_object(packfile, tmp_path, monkeypatch):
    """BadPack, the right content, or content that the hash gives away (section 1, rule 5)."""
    monkeypatch.setattr(packfile, "CACHE", 0)
    entries, expected = small()
    pack, idx = made(tmp_path, entries)
    good = pack.read_bytes()
    wrong = []

    def look(at):
        try:
            (opened,) = packfile.look_again(tmp_path)
        except packfile.BadPack:
            return
        for oid, right in expected.items():
            try:
                got = opened.read(oid)
                assert got[0] in KINDS, at
                if got != right and oid_of(*got) == oid:
                    wrong.append((at, oid, "read"))
            except packfile.BadPack as e:
                assert pack.stem in str(e), at
            try:
                kind, size = opened.size(oid)
                assert kind in KINDS and isinstance(size, int), at
            except packfile.BadPack:
                pass

    def all_positions():
        for at in range(len(good)):
            for flip in (0x01, 0x90):
                rewrite(pack, with_bytes(good, at, bytes([good[at] ^ flip])), idx)
                look(at)

    within(120, all_positions)
    assert wrong == []


def blob(data=b"hello\n"):
    return whole("blob", data)


A, B = "1" * 40, "2" * 40
ONE_X = appending(b"", b"x")

BROKEN = {
    "two-ref-deltas-name-each-other": [
        Entry(A, REF, ONE_X, base=B),
        Entry(B, REF, ONE_X, base=A),
    ],
    "ref-delta-names-itself": [Entry(A, REF, ONE_X, base=A)],
    "ofs-and-ref-in-a-circle": [Entry(A, REF, ONE_X, base=B), Entry(B, OFS, ONE_X, base=0)],
    "ref-base-not-in-the-pack": [Entry(A, REF, ONE_X, base=B)],
    "ofs-distance-0": [Entry(A, OFS, ONE_X, distance=0)],
    "ofs-before-the-start": [Entry(A, OFS, ONE_X, distance=1000)],
    "ofs-into-the-pack-header": [Entry(A, OFS, ONE_X, distance=8)],
    "type-0": [Entry(A, 0, b"x")],
    "type-5": [Entry(A, 5, b"x")],
    "longer-than-the-header-says": [Entry(A, BLOB, b"hello\n", size=5)],
    "shorter-than-the-header-says": [Entry(A, BLOB, b"hello\n", size=7)],
    "header-says-an-enormous-size": [Entry(A, BLOB, b"hello\n", size=2**70)],
    "not-zlib": [Entry(A, BLOB, b"hello\n", packed=b"not zlib at all")],
    "delta-for-another-base": [blob(), Entry(A, OFS, appending(b"abc", b"x"), base=0)],
    "delta-with-reserved-0": [blob(), Entry(A, OFS, number(6) + number(1) + b"\0", base=0)],
    "delta-cut": [blob(), Entry(A, OFS, number(6), base=0)],
}


@pytest.mark.parametrize("entries", BROKEN.values(), ids=BROKEN.keys())
def test_a_broken_entry_is_bad_pack_naming_the_file(packfile, tmp_path, entries):
    pack, _ = made(tmp_path, entries)
    opened = only_pack(packfile, tmp_path)
    with pytest.raises(packfile.BadPack) as caught:
        within(10, lambda: opened.read(A))
    assert pack.stem in str(caught.value)


@pytest.mark.parametrize("claimed", [2**31, 2**63 - 1, 2**63, 2**64],
                         ids=["2**31", "2**63-1", "2**63", "2**64"])
@pytest.mark.parametrize("delta", [False, True], ids=["whole", "delta"])
def test_an_entry_that_claims_a_huge_size_is_bad_pack(packfile, tmp_path, delta, claimed):
    data = appending(b"hello\n", b"x") if delta else b"hello\n"
    entry = Entry(A, OFS if delta else BLOB, data, base=0, size=claimed)
    pack, _ = made(tmp_path, [blob(), entry])
    opened = only_pack(packfile, tmp_path)
    with pytest.raises(packfile.BadPack) as caught:
        within(10, lambda: opened.read(A))
    assert pack.stem in str(caught.value)


CIRCLES = [name for name in BROKEN if "circle" in name or "each-other" in name or "itself" in name]


@pytest.mark.parametrize("name", [*CIRCLES, "ref-base-not-in-the-pack", "ofs-distance-0"])
def test_size_of_a_chain_without_an_end_is_bad_pack(packfile, tmp_path, name):
    made(tmp_path, BROKEN[name])
    opened = only_pack(packfile, tmp_path)
    with pytest.raises(packfile.BadPack):
        within(10, lambda: opened.size(A))


@pytest.mark.parametrize("position", [3, 10**6, 0x80000000, 0x80000005], ids=hex)
def test_a_position_that_leads_nowhere_is_bad_pack(packfile, tmp_path, position):
    # The last two point into a table of 64-bit positions that this index doesn't have.
    pack, rows = build_pack([blob()])
    place(tmp_path, pack, build_idx([(rows[0][0], position, rows[0][2])], pack[-20:]))
    with pytest.raises(packfile.BadPack):
        opened = only_pack(packfile, tmp_path)
        opened.read(rows[0][0])


def test_a_pack_of_version_4_is_refused(packfile, tmp_path):
    pack, _ = made(tmp_path, small()[0], version=4)
    refused(packfile, tmp_path, pack.stem)


# --- memory --------------------------------------------------------------------


def zeros(mib):
    squeeze = zlib.compressobj()
    out = [squeeze.compress(bytes(1 << 20)) for _ in range(mib)]
    return b"".join([*out, squeeze.flush()])


@pytest.mark.parametrize("delta", [False, True], ids=["whole", "delta"])
def test_an_entry_that_unpacks_to_far_more_than_it_says_is_refused_early(packfile, tmp_path, delta):
    bomb = Entry(A, OFS if delta else BLOB, b"", base=0, size=10, packed=zeros(64))
    made(tmp_path, [blob(), bomb])
    opened = only_pack(packfile, tmp_path)

    def read():
        with pytest.raises(packfile.BadPack):
            opened.read(A)

    assert peak_of(read) < 1 << 20


def test_a_delta_that_would_give_far_too_much_is_refused_early(packfile, tmp_path):
    base = bytes(65537)
    delta = number(len(base)) + number(10) + b"\x80" * 3000  # 196 MB if carried out
    made(tmp_path, [blob(base), Entry(A, OFS, delta, base=0)])
    opened = only_pack(packfile, tmp_path)

    def read():
        with pytest.raises(packfile.BadPack):
            opened.read(A)

    assert peak_of(read) < 1 << 20


def test_the_cache_drops_the_longest_unused_not_the_oldest(packfile, tmp_path, monkeypatch):
    entries, tips = [], []
    for letter in (b"a", b"b", b"c"):  # three chains: a base of 100 bytes, a result of 101
        base, at = letter * 100, len(entries)
        tips.append((blob_oid(base + b"x"), ("blob", base + b"x")))
        entries += [blob(base), Entry(tips[-1][0], OFS, appending(base, b"x"), base=at)]
    made(tmp_path, entries)
    opened = only_pack(packfile, tmp_path)
    # Room for two results but not three, whether or not the whole bases are kept too.
    monkeypatch.setattr(packfile, "CACHE", 3 * 101 - 1)
    delta = importlib.import_module("tgit.delta")
    real, applied = delta.apply, []
    monkeypatch.setattr(delta, "apply", lambda *args: applied.append(1) or real(*args))

    def cost(chain_):
        applied.clear()
        oid, expected = tips[chain_]
        assert opened.read(oid) == expected
        return len(applied)

    assert [cost(0), cost(1)] == [1, 1]
    assert cost(0) == 0  # used again: now chain 1 is the longest unused
    assert cost(2) == 1  # something has to go
    assert cost(0) == 0  # not this one, although it was added first


def big_ones(objects):
    return [oid for oid, (_, data) in objects.items() if len(data) > 4 << 20]


def test_size_of_a_big_object_unpacks_only_a_little(packfile, git_packs, git_objects):
    opened = only_pack(packfile, git_packs("default").repo)
    for oid in big_ones(git_objects):
        assert peak_of(lambda: opened.size(oid)) < 4 << 20


def kept_after_reading(opened, oids):
    """Bytes still held once every result has been dropped."""
    gc.collect()
    tracemalloc.start()
    try:
        for oid in oids:
            opened.read(oid)
        gc.collect()
        return tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()


def test_the_kept_bytes_stay_within_cache(packfile, git_packs, git_objects, monkeypatch):
    made_ = git_packs("deep")
    blobs = [oid for oid, (_, data) in git_objects.items() if 1000 < len(data) < 4 << 20]
    deltas = [oid for oid in blobs if depths(made_)[oid]]
    assert sum(len(git_objects[oid][1]) for oid in deltas) > 2_000_000
    opened = only_pack(packfile, made_.repo)
    monkeypatch.setattr(packfile, "CACHE", 200_000)
    assert kept_after_reading(opened, blobs) < 200_000 + 500_000


def test_nothing_over_4_mib_is_kept(packfile, git_packs, git_objects, monkeypatch):
    opened = only_pack(packfile, git_packs("default").repo)
    monkeypatch.setattr(packfile, "CACHE", 64 << 20)
    assert kept_after_reading(opened, big_ones(git_objects)) < 4 << 20


# --- files ---------------------------------------------------------------------


def test_reading_a_pack_that_was_deleted_raises_vanished(packfile, tmp_path):
    entries, expected = small()
    pack, _ = made(tmp_path, entries)
    opened = only_pack(packfile, tmp_path)
    pack.unlink()
    for oid in expected:
        with pytest.raises(packfile.Vanished):
            opened.read(oid)
        with pytest.raises(packfile.Vanished):
            opened.size(oid)


def test_no_file_stays_open_after_opening_and_reading(packfile, tmp_path):
    entries, expected = small()
    pack, idx = made(tmp_path, entries)
    opened = only_pack(packfile, tmp_path)
    for oid in expected:
        opened.read(oid)
        opened.size(oid)
    os.unlink(pack)  # Windows refuses this while a file is open
    os.unlink(idx)


def test_no_file_stays_open_after_a_failing_read(packfile, tmp_path):
    pack, idx = made(tmp_path, BROKEN["not-zlib"])
    opened = only_pack(packfile, tmp_path)
    with pytest.raises(packfile.BadPack) as caught:  # kept, and its traceback with it
        opened.read(A)
    os.unlink(pack)
    os.unlink(idx)
    assert caught.value


def test_no_file_stays_open_after_a_bad_index(packfile, tmp_path):
    pack, idx = made(tmp_path, small()[0])
    idx.write_bytes(idx.read_bytes()[:-1])
    with pytest.raises(packfile.BadPack):
        packfile.look_again(tmp_path)
    os.unlink(pack)
    os.unlink(idx)


# --- threads -------------------------------------------------------------------


@pytest.mark.parametrize("cache", [100_000, 32 << 20], ids=["small-cache", "full-cache"])
def test_threads_reading_the_same_packs_get_the_right_objects(
    packfile, git_packs, git_objects, monkeypatch, cache
):
    monkeypatch.setattr(packfile, "CACHE", cache)
    repo = git_packs("deep").repo
    names = [oid for oid, (_, data) in git_objects.items() if len(data) < 4 << 20]

    def work(seed):
        rng = random.Random(seed)
        wrong = []
        for i, oid in enumerate(rng.sample(names, 200)):
            if i % 40 == 0:
                (opened,) = packfile.look_again(repo)
            else:
                (opened,) = packfile.known(repo)
            if opened.read(oid) != git_objects[oid]:
                wrong.append(oid)
        return wrong

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(work, range(8))) == [[]] * 8


# --- entries() (section 5) -------------------------------------------------------


def as_entries(made_):
    """[(name, start, end, crc)] by position, from `git verify-pack -v` and `git show-index`."""
    shown = run_git("show-index", cwd=made_.repo, input=made_.idx.read_bytes()).decode()
    crcs = {f[1]: int(f[2].strip("()"), 16) for f in map(str.split, shown.splitlines())}
    rows = [(f[0], int(f[4]), int(f[4]) + int(f[3]), crcs[f[0]]) for f in made_.listing]
    return sorted(rows, key=lambda r: r[1])


@pytest.mark.parametrize("name", VARIANTS)
def test_entries_are_what_git_says_by_position(packfile, git_packs, name):
    made_ = git_packs(name)
    pack = only_pack(packfile, made_.repo)
    assert [tuple(e) for e in pack.entries()] == as_entries(made_)


def test_entries_come_from_the_index_alone(packfile, tmp_path):
    entries, _ = small()
    data, rows = build_pack(entries)
    path, _ = place(tmp_path, data, build_idx(rows, data[-20:]))
    pack = only_pack(packfile, tmp_path)
    path.unlink()
    ends = [start for _, start, _ in rows[1:]] + [len(data) - 20]
    expected = [(oid, start, end, crc) for (oid, start, crc), end in zip(rows, ends)]
    assert [tuple(e) for e in pack.entries()] == expected


def test_entries_of_an_empty_pack_are_none(packfile, tmp_path):
    data, rows = build_pack([])
    place(tmp_path, data, build_idx(rows, data[-20:]))
    assert list(only_pack(packfile, tmp_path).entries()) == []
