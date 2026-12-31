"""Deltas: an object written as "copy these bytes of the base, insert these new ones".

Git's format: the size of the base, the size of the result (both base 128, lowest digits
first, the top bit saying "more follows"), then the instructions. Only bytes: no repo, no
files.
"""

from tgit.repo import TgitError

MAX_NUMBER = 10  # bytes of one size: 70 bits, far more than any file has
BLOCK = 16  # equal stretches shorter than this are not looked for


class BadDelta(TgitError):
    """Instructions that don't give what they announce, or that reach outside the base."""


def _number(delta, at):
    """(the size that starts at `at`, the position after it)."""
    value = 0
    for count, byte in enumerate(delta[at : at + MAX_NUMBER]):
        value |= (byte & 127) << 7 * count
        if byte < 128:
            return value, at + count + 1
    raise BadDelta("bad delta: a size is cut or too long")


def sizes(delta):
    """(size of the base, size of the result, where the instructions begin)."""
    base_size, at = _number(delta, 0)
    result_size, at = _number(delta, at)
    return base_size, result_size, at


def apply(base, delta):
    """The bytes the instructions build from `base`. O(size of the delta and the result).

    The result is never longer than announced: each piece is checked before it is added.
    """
    base_size, result_size, at = sizes(delta)
    if base_size != len(base):
        raise BadDelta(f"bad delta: for a base of {base_size} bytes, not {len(base)}")
    base, out, end = memoryview(base), bytearray(), len(delta)
    while at < end:
        code = delta[at]
        at += 1
        if code & 128:  # copy: bits 0-3 say which offset bytes follow, bits 4-6 which size bytes
            args = 0
            for bit in range(7):
                if code & (1 << bit):
                    if at == end:
                        raise BadDelta("bad delta: a copy is cut")
                    args |= delta[at] << 8 * bit
                    at += 1
            source, start, length = base, args & 0xFFFFFFFF, args >> 32 or 0x10000
            if start + length > len(base):
                raise BadDelta("bad delta: a copy reaches outside the base")
        elif code:  # insert: the next `code` bytes
            source, start, length = delta, at, code
            at += code
            if at > end:
                raise BadDelta("bad delta: an insert is cut")
        else:
            raise BadDelta("bad delta: instruction 0")
        if len(out) + length > result_size:
            raise BadDelta("bad delta: the result is longer than announced")
        out += source[start : start + length]
    if len(out) != result_size:
        raise BadDelta("bad delta: the result is shorter than announced")
    return bytes(out)


class Base:
    """`data` prepared for being compared with: where each of its blocks starts. Only the
    blocks at multiples of 16 are noted, each content once (its first place), so preparing
    is O(len(data)) and a look-up never has a list of candidates to go through."""

    def __init__(self, data):
        self.data = data
        last = min(len(data), 1 << 32) - BLOCK  # a copy names its start in 4 bytes
        starts = range(last - last % BLOCK, -1, -BLOCK) if last >= 0 else ()
        self.blocks = {data[at : at + BLOCK]: at for at in starts}


def make(base, new, limit):
    """A delta that turns base.data into `new`, shorter than `limit` bytes, or None.

    One pass over `new`: where its next 16 bytes are a block of the base, the equal stretch
    is stretched both ways and copied; all else is inserted. Any stretch of 31 equal bytes
    holds a whole block. O(len(new)), whatever the bytes: a match is left behind for good,
    and backwards it can only take what is not yet written.
    """
    data, look_up = base.data, base.blocks.get
    out = bytearray(_size(len(data)) + _size(len(new)))
    at = done = 0  # in `new`: where to look, and up to where `out` covers it
    while at <= len(new) - BLOCK:
        start = look_up(new[at : at + BLOCK])
        if start is None:
            at += 1
            if len(out) + at - done >= limit:  # each inserted byte takes one at least
                return None
            continue
        while start and at > done and data[start - 1] == new[at - 1]:
            start, at = start - 1, at - 1
        length = _equal(data, start, new, at)
        _insert(out, new[done:at])
        _copy(out, start, length)
        at = done = at + length
        if len(out) >= limit:
            return None
    _insert(out, new[done:])
    return bytes(out) if len(out) < limit else None


def _equal(a, i, b, j):
    """How many bytes are the same from a[i] and b[j] on: ever longer slices, then shorter."""
    most = min(len(a) - i, len(b) - j)
    found, step = 0, BLOCK
    while found < most:
        step = min(step, most - found)
        if a[i + found : i + found + step] == b[j + found : j + found + step]:
            found, step = found + step, step * 2
        elif step == 1:
            break
        else:
            step //= 2
    return found


def _size(number):
    out = bytearray()
    while number > 127:
        out.append(number & 127 | 128)
        number >>= 7
    out.append(number)
    return bytes(out)


def _insert(out, data):
    for at in range(0, len(data), 127):
        piece = data[at : at + 127]
        out.append(len(piece))
        out += piece


def _copy(out, start, length):
    """Copy instructions of at most 64 KiB each, zero bytes of start and length left out."""
    while length:
        size = min(length, 0x10000)  # which is written as no size at all
        args = start.to_bytes(4, "little") + (size & 0xFFFF).to_bytes(3, "little")
        code = 128 | sum(1 << bit for bit, byte in enumerate(args) if byte)
        out.append(code)
        out += bytes(byte for byte in args if byte)
        start, length = start + size, length - size
