"""Deltas: an object written as "copy these bytes of the base, insert these new ones".

Git's format: the size of the base, the size of the result (both base 128, lowest digits
first, the top bit saying "more follows"), then the instructions. Only bytes: no repo, no
files.
"""

from tgit.repo import TgitError

MAX_NUMBER = 10  # bytes of one size: 70 bits, far more than any file has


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
