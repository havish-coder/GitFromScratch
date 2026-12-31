"""M5b section 2: deltas. Pure bytes; the second implementation below is checked against Git."""

import random
import tracemalloc

import pytest

from test_packfile import OFS, REF, Entry, blob_oid, build_idx, build_pack, place, whole


@pytest.fixture
def delta():
    import tgit.delta

    return tgit.delta


# --- building deltas, and a slow second implementation --------------------------


def number(n, width=None):
    """Base 128, lowest digit first. `width` pads with empty digits."""
    out = bytearray()
    while n > 127 or (width and len(out) < width - 1):
        out.append(128 | (n & 127))
        n >>= 7
    out.append(n)
    return bytes(out)


def copy(offset, size, extra=0):
    """A copy instruction. Bits in `extra` send that byte even though it is zero."""
    code, args = 128, bytearray()
    size = 0 if size == 65536 else size
    values = [(offset >> 8 * i) & 255 for i in range(4)] + [(size >> 8 * i) & 255 for i in range(3)]
    for bit, value in enumerate(values):
        if value or extra & (1 << bit):
            code |= 1 << bit
            args.append(value)
    return bytes([code]) + bytes(args)


def insert(data):
    return bytes([len(data)]) + data


def make_delta(base_size, result_size, *instructions):
    return number(base_size) + number(result_size) + b"".join(instructions)


class Refused(Exception):
    pass


def slow_apply(base, data):
    """The rules of section 2, one byte at a time."""
    stream = iter(data)

    def byte():
        value = next(stream, None)
        if value is None:
            raise Refused("cut")
        return value

    def read_number():
        value = 0
        for i in range(10):
            b = byte()
            value += (b % 128) * 128**i
            if b < 128:
                return value
        raise Refused("number too long")

    if read_number() != len(base):
        raise Refused("base size")
    wanted = read_number()
    out = bytearray()
    for code in stream:
        if code >= 128:
            offset = sum(byte() * 256**i for i in range(4) if code & (1 << i))
            size = sum(byte() * 256**i for i in range(3) if code & (16 << i)) or 65536
            if offset + size > len(base):
                raise Refused("outside the base")
            out += base[offset : offset + size]
        elif code:
            for _ in range(code):
                out.append(byte())
        else:
            raise Refused("reserved")
        if len(out) > wanted:
            raise Refused("too long")
    if len(out) != wanted:
        raise Refused("too short")
    return bytes(out)


def random_case(rng):
    """(base, delta, result) built from random instructions."""
    base = rng.randbytes(rng.choice([0, 1, 50, 3000, 70000, 200000]))
    out, instructions = bytearray(), []
    for _ in range(rng.randrange(0, 12)):
        if base and rng.random() < 0.6:
            offset = rng.randrange(len(base))
            size = rng.randint(1, len(base) - offset)
            if len(base) - offset >= 65536 and rng.random() < 0.3:
                size = 65536
            instructions.append(copy(offset, size, rng.randrange(128) if size != 65536 else 0))
            out += base[offset : offset + size]
        else:
            data = rng.randbytes(rng.randint(1, 127))
            instructions.append(insert(data))
            out += data
    return base, make_delta(len(base), len(out), *instructions), bytes(out)


def test_git_resolves_our_random_deltas_as_the_slow_version_does(scratch, git):
    # Checks the test's own helpers, not tgit: Git is the judge of the slow version.
    rng = random.Random(1)
    entries, results = [], []
    for _ in range(25):
        base, data, result = random_case(rng)
        assert slow_apply(base, data) == result
        if blob_oid(base) not in [e.oid for e in entries]:
            entries.append(whole("blob", base))
        if blob_oid(result) not in [e.oid for e in entries]:
            entries.append(Entry(blob_oid(result), REF, data, base=blob_oid(base)))
            results.append(result)
    assert any(e.type == REF for e in entries) and not any(e.type == OFS for e in entries)
    git("init", "-q", "--bare", ".tgit", cwd=scratch)
    pack, rows = build_pack(entries)
    place(scratch / ".tgit", pack, build_idx(rows, pack[-20:]))
    for result in results:
        assert git("--git-dir=.tgit", "cat-file", "blob", blob_oid(result), cwd=scratch) == result


# --- sizes ----------------------------------------------------------------------


@pytest.mark.parametrize("base", [0, 1, 127, 128, 16383, 16384, 2**32, 2**63, 2**69])
def test_sizes_reads_both_numbers_and_says_where_instructions_begin(delta, base):
    head = number(base) + number(base // 2 + 5)
    assert delta.sizes(head + insert(b"abc")) == (base, base // 2 + 5, len(head))


def test_sizes_needs_only_the_first_20_bytes(delta):
    head = number(2**69) + number(2**64)
    assert len(head) == 20
    whole_delta = head + insert(b"x" * 100)
    assert delta.sizes(whole_delta[:20]) == delta.sizes(whole_delta) == (2**69, 2**64, 20)


def test_sizes_accepts_a_number_padded_to_10_bytes(delta):
    assert delta.sizes(number(5, width=10) + number(7)) == (5, 7, 11)


BAD_SIZES = {
    "nothing": b"",
    "first-cut": b"\x80",
    "second-missing": b"\x05",
    "second-cut": b"\x05\x85",
    "first-of-11-bytes": number(5, width=11) + b"\x05",
    "second-of-11-bytes": b"\x05" + number(5, width=11),
    "endless": b"\xff" * 40,
}


@pytest.mark.parametrize("data", BAD_SIZES.values(), ids=BAD_SIZES.keys())
def test_sizes_refuses_a_cut_or_too_long_number(delta, data):
    with pytest.raises(delta.BadDelta):
        delta.sizes(data)
    with pytest.raises(delta.BadDelta):
        delta.apply(b"12345", data)


def test_bad_delta_is_a_tgit_error(delta):
    from tgit.repo import TgitError

    assert issubclass(delta.BadDelta, TgitError)


# --- apply ----------------------------------------------------------------------

BASE = b"0123456789abcdef"


def test_apply_copies_from_the_base(delta):
    data = make_delta(16, 8, copy(10, 6), copy(0, 2))
    assert delta.apply(BASE, data) == b"abcdef01"


def test_apply_inserts_new_bytes(delta):
    data = make_delta(16, 130, insert(b"\0" * 127), insert(b"xyz"))
    assert delta.apply(BASE, data) == b"\0" * 127 + b"xyz"


def test_apply_mixes_copy_and_insert(delta):
    data = make_delta(16, 9, copy(0, 3), insert(b"---"), copy(13, 3))
    assert delta.apply(BASE, data) == b"012---def"


def test_apply_gives_an_empty_result(delta):
    assert delta.apply(BASE, make_delta(16, 0)) == b""
    assert delta.apply(b"", make_delta(0, 0)) == b""


@pytest.mark.parametrize("instruction", [b"\x80", b"\x90\x00", b"\xf0\x00\x00\x00"])
def test_copy_size_0_means_65536(delta, instruction):
    base = random.Random(2).randbytes(70000)
    assert delta.apply(base, make_delta(70000, 65536, instruction)) == base[:65536]


def test_copy_with_every_combination_of_offset_and_size_bytes(delta):
    base = random.Random(3).randbytes(17 << 20)
    offset_bytes, size_bytes = (3, 2, 1, 1), (5, 1, 1)
    instructions, expected = [], bytearray()
    for flags in range(128):
        args = bytearray()
        offset = size = 0
        for i, value in enumerate(offset_bytes):
            if flags & (1 << i):
                args.append(value)
                offset |= value << 8 * i
        for i, value in enumerate(size_bytes):
            if flags & (16 << i):
                args.append(value)
                size |= value << 8 * i
        instructions += [bytes([128 | flags]) + bytes(args), insert(b"|%d|" % flags)]
        expected += base[offset : offset + (size or 65536)] + b"|%d|" % flags
    result = delta.apply(base, make_delta(len(base), len(expected), *instructions))
    assert result == bytes(expected)


REFUSED = {
    "base-too-long": make_delta(17, 1, insert(b"x")),
    "base-too-short": make_delta(15, 1, insert(b"x")),
    "copy-past-the-end": make_delta(16, 8, copy(10, 7)),
    "copy-from-past-the-end": make_delta(16, 1, copy(17, 1)),
    "copy-of-64k-from-small-base": make_delta(16, 65536, b"\x80"),
    "copy-missing-offset-byte": make_delta(16, 1, b"\x91"),
    "copy-missing-size-byte": make_delta(16, 1, b"\x91\x00"),
    "insert-cut": make_delta(16, 5, b"\x05abc"),
    "insert-with-nothing": make_delta(16, 5, b"\x05"),
    "reserved-0": make_delta(16, 1, insert(b"x"), b"\x00"),
    "reserved-0-first": make_delta(16, 0, b"\x00"),
    "result-longer-by-insert": make_delta(16, 2, insert(b"abc")),
    "result-longer-by-copy": make_delta(16, 2, copy(0, 3)),
    "longer-at-the-last-instruction": make_delta(16, 3, copy(0, 3), insert(b"x")),
    "result-shorter": make_delta(16, 4, insert(b"abc")),
    "announced-but-no-instructions": make_delta(16, 1),
    "announces-enormous": make_delta(16, 2**69, insert(b"x")),
}


@pytest.mark.parametrize("data", REFUSED.values(), ids=REFUSED.keys())
def test_apply_refuses(delta, data):
    with pytest.raises(Refused):
        slow_apply(BASE, data)
    with pytest.raises(delta.BadDelta):
        delta.apply(BASE, data)


def test_a_result_that_would_get_too_long_stops_early(delta):
    base = bytes(65537)  # one more than a copy, so every copy really takes memory
    data = make_delta(len(base), 10, b"\x80" * 3000)  # 3000 copies are 196 MB
    tracemalloc.start()
    try:
        with pytest.raises(delta.BadDelta):
            delta.apply(base, data)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1 << 20


def test_random_deltas_give_what_the_slow_version_gives(delta):
    rng = random.Random(4)
    for case in range(300):
        base, data, result = random_case(rng)
        assert delta.apply(base, data) == result == slow_apply(base, data), case


def test_every_changed_byte_gives_bad_delta_or_the_right_bytes_never_another_error(delta):
    base = bytes(range(200))
    good = make_delta(200, 80, copy(3, 40), insert(b"hello"), copy(150, 30), copy(0, 5, extra=127))
    assert slow_apply(base, good) == base[3:43] + b"hello" + base[150:180] + base[:5]
    wrong = []
    for position in range(len(good)):
        for value in range(256):
            data = good[:position] + bytes([value]) + good[position + 1 :]
            try:
                expected = slow_apply(base, data)
            except Refused:
                expected = None
            try:
                got = delta.apply(base, data)
            except delta.BadDelta:
                got = None
            if got != expected:
                wrong.append((position, value))
    assert wrong == []


def test_every_cut_of_a_delta_is_refused(delta):
    good = make_delta(16, 12, copy(2, 4), insert(b"hello"), copy(0, 3, extra=127))
    assert delta.apply(BASE, good) == b"2345hello012"
    for length in range(len(good)):
        with pytest.raises(delta.BadDelta):
            delta.apply(BASE, good[:length])


def test_one_copy_that_is_far_too_long_is_not_built_first(delta):
    base = bytes(1 << 24)  # made before the measuring starts
    data = make_delta(len(base), 10, copy(0, 0xFFFFFF))  # one instruction, 16 MiB
    tracemalloc.start()
    try:
        with pytest.raises(delta.BadDelta):
            delta.apply(base, data)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1 << 20
