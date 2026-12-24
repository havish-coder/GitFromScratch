"""`.tgit/config`, in the part of Git's format tgit needs.

The file is parsed into items (section headers and `name = value` entries) that know where
they are in its bytes. Reading looks at the items; writing cuts and inserts bytes at those
places. So every byte that isn't being changed stays as it was. `repo` is the path of .tgit.
"""

import re
from collections import namedtuple
from contextlib import contextmanager

from tgit.refs import check_remote_name
from tgit.repo import TgitError, fold, locked, read_file

# A header has name None. `section` and `name` are lower case, as Git compares them;
# `spelled` is the header's name as written, `value` the undecoded bytes (None without "=").
Item = namedtuple("Item", "section subsection spelled name value start end")

BOM = b"\xef\xbb\xbf"
BLANK = re.compile(rb"(?:[ \t\r\n]+|[#;][^\n]*)*+")  # everything between two items
HEADER = re.compile(rb'\[([A-Za-z0-9.-]+)(?:[ \t\r]+"((?:[^"\\\n]|\\[^\n])*+)")?\]')
NAME = re.compile(rb"([A-Za-z][A-Za-z0-9-]*)[ \t]*(?:(=)|\r?\n|\Z)")
# A value ends at a newline that is neither escaped nor inside quotes; a comment may precede it.
ESCAPE = rb'\\(?:\r?\n|[tbn\\"]|\Z)'
VALUE = re.compile(
    rb'((?:[^"\\\n#;]|' + ESCAPE + rb'|"(?:[^"\\\n]|' + ESCAPE + rb')*+")*+)'
    rb"(?:[#;][^\n]*)?(?:\n|\Z)"
)
TOKEN = re.compile(rb'\\(\r\n|[\s\S]|)|"|[ \t\r\n]|[^\\" \t\r\n]+')
NEWLINE = re.compile(rb"\r?\n")


# --- reading -------------------------------------------------------------------


def _parse(data):
    """Yield the items in file order. TgitError for anything Git or tgit would not accept."""

    def bad(position, what="bad line"):
        line = data.count(b"\n", 0, position) + 1
        raise TgitError(f".tgit/config: {what} {line}")

    if b"\0" in data:
        bad(data.index(b"\0"), "NUL byte in line")
    position = len(BOM) if data.startswith(BOM) else 0
    header = None
    while (position := BLANK.match(data, position).end()) < len(data):
        if match := HEADER.match(data, position):
            spelled, canonical = match[1], match[1].lower()
            if match[2] is not None:  # a quoted subsection keeps its case
                quoted = b"." + re.sub(rb"\\(.)", rb"\1", match[2])
                spelled, canonical = spelled + quoted, canonical + quoted
            section, dot, subsection = canonical.partition(b".")
            if section in (b"include", b"includeif"):
                bad(position, "include is not supported, in line")
            subsection = subsection if dot else None
            header = Item(section, subsection, spelled, None, None, position, match.end())
            yield header
        else:
            match = NAME.match(data, position)
            if not match or header is None:
                bad(position)
            value, end = None, match.end()
            if match[2]:
                found = VALUE.match(data, end)
                if not found:
                    bad(position)
                value, end = found[1], found.end()
            yield header._replace(name=match[1].lower(), value=value, start=position, end=end)
        position = header.end if match.re is HEADER else end


def _decode(raw):
    """The text a written value stands for: quotes and escapes resolved, and blanks outside
    quotes dropped at both ends."""
    out, held, quoted = bytearray(), bytearray(), False
    for match in TOKEN.finditer(raw):
        token, escaped = match[0], match[1]
        if not quoted and token in (b" ", b"\t", b"\r", b"\n"):
            if out:
                held += token  # kept only if something else follows
            continue
        out += held
        held.clear()
        if token == b'"':
            quoted = not quoted
        elif escaped is None:
            out += token
        elif not escaped.endswith(b"\n"):  # else the line goes on
            out += {b"t": b"\t", b"b": b"\b", b"n": b"\n"}.get(escaped, escaped)
    return out.decode("utf-8")


def _load(repo):
    try:
        return read_file(repo / "config")
    except FileNotFoundError:
        return b""


def _split(key):
    """(section, subsection or None, name) of "section[.subsection].name", as bytes."""
    section, dot, rest = key.encode("utf-8").partition(b".")
    subsection, second, name = rest.rpartition(b".")
    if (
        not dot
        or not re.fullmatch(rb"[A-Za-z0-9-]+", section)
        or not re.fullmatch(rb"[A-Za-z][A-Za-z0-9-]*", name)
        or re.search(rb"[\n\0]", subsection)
    ):
        raise TgitError(f"not a valid config key: {key!r}")
    return section, subsection if second else None, name


def _value(key, item):
    if item.value is None:
        raise TgitError(f".tgit/config: {key} has no value")
    return _decode(item.value)


def _entries(repo, key):
    """The entries of `key`, in file order."""
    section, subsection, name = _split(key)
    wanted = (section.lower(), subsection, name.lower())
    items = _parse(_load(repo))  # to the end: a bad line anywhere is an error
    return [item for item in items if (item.section, item.subsection, item.name) == wanted]


def get(repo, key):
    """The value of `key`, or None; if it is there more than once, the last one."""
    found = _entries(repo, key)
    return _value(key, found[-1]) if found else None


def get_all(repo, key):
    """Every value of `key`, in file order."""
    return [_value(key, item) for item in _entries(repo, key)]


def remotes(repo):
    """{name: url or None} for every remote that has a key, sorted by name."""
    found = {}
    for item in _parse(_load(repo)):
        if item.section == b"remote" and item.subsection is not None and item.name:
            name = item.subsection.decode("utf-8")
            found.setdefault(name, None)
            if item.name == b"url":
                found[name] = _value(f"remote.{name}.url", item)
    return dict(sorted(found.items()))


def upstream(repo, branch):
    """(remote, branch name there) that `branch` follows, or None."""
    remote = get(repo, f"branch.{branch}.remote")
    merge = get(repo, f"branch.{branch}.merge")
    if remote is None or merge is None:
        return None
    if not merge.startswith("refs/heads/"):
        raise TgitError(f".tgit/config: branch.{branch}.merge is not a branch: {merge!r}")
    return remote, merge.removeprefix("refs/heads/")


# --- writing -------------------------------------------------------------------


def _change(repo, edit):
    """Replace the file with edit(its bytes). It is read under the lock, so that no other
    writer's change is lost, and replaced once, so that it is never half written."""
    with locked(repo / "config") as replace:
        old = _load(repo)
        new = edit(old)
        if new != old:
            replace(new)


def _ended(data):
    """`data` with a newline at its end, unless there is no text at all."""
    return data if data in (b"", BOM) or data.endswith(b"\n") else data + b"\n"


def _line(name, value):
    """An entry as Git writes it."""
    if "\0" in value:
        raise TgitError("a config value can't hold a NUL byte")
    text = value.encode("utf-8")
    quote = b'"' if text[:1] == b" " or text[-1:] == b" " or re.search(rb"[#;\r]", text) else b""
    for plain, escaped in ((b"\\", b"\\\\"), (b'"', b'\\"'), (b"\t", b"\\t"), (b"\n", b"\\n")):
        text = text.replace(plain, escaped)
    return b"\t%s = %s%s%s\n" % (name, quote, text, quote)


def _header(section, subsection):
    if subsection is None:
        return b"[%s]\n" % section
    escaped = subsection.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
    return b'[%s "%s"]\n' % (section, escaped)


def _set(data, key, value):
    """`data` with `key` holding `value`: its entry replaced, or a new one put after the
    last item of its section, or a new section at the end."""
    section, subsection, name = _split(key)
    wanted = (section.lower(), subsection)
    items = [item for item in _parse(data) if (item.section, item.subsection) == wanted]
    entries = [item for item in items if item.name == name.lower()]
    line = _line(name, value)
    if len(entries) > 1:
        raise TgitError(f".tgit/config has {key} more than once: edit the file by hand")
    if entries:
        before = data[: entries[0].start].rstrip(b" \t")
        return _ended(before) + line + data[entries[0].end :]
    if not items:
        return _ended(data) + _header(section, subsection) + line
    at = items[-1].end
    if items[-1].name is None and (newline := NEWLINE.match(data, at)):
        at = newline.end()  # anything else on the header's line ends up after the new entry
    return _ended(data[:at]) + line + data[at:]


def set_values(repo, values):
    """Set every {key: value}, all of them or none."""

    def edit(data):
        for key, value in values.items():
            data = _set(data, key, value)
        return data

    _change(repo, edit)


def drop_section(repo, section, subsection):
    """Remove every [section "subsection"] with all up to the next header, as Git does.
    The name is matched as it is spelled in the file."""
    wanted = f"{section}.{subsection}".encode("utf-8")

    def edit(data):
        headers = [item for item in _parse(data) if item.name is None]
        starts = [len(data[: item.start].rstrip(b" \t")) for item in headers] + [len(data)]
        for number in reversed(range(len(headers))):  # from the end: positions stay true
            if headers[number].spelled == wanted:
                data = data[: starts[number]] + data[starts[number + 1] :]
        return data

    _change(repo, edit)


def _check_url(url):
    """The URL itself is never put in an error: it may hold a password."""
    if not url or re.search(r"[\x00-\x1f\x7f]", url):
        raise TgitError("a remote's URL must not be empty or hold control characters")
    # In a web address, any "@": a password may hold a "/" and so seem to end the host.
    if re.match("(?i)https?:.*@|[a-z][a-z0-9+.-]*://[^/?#]*@", url):
        raise TgitError("a URL with a user name or password is not accepted: use `tgit login`")


def add_remote(repo, name, url):
    """Add remote `name`, which must differ from every other in more than case."""
    check_remote_name(name)
    _check_url(url)

    def edit(data):
        for item in _parse(data):
            other = (item.subsection or b"").decode("utf-8", "replace")
            if item.section == b"remote" and fold(other) == fold(name):
                raise TgitError(f"remote '{other}' already exists")
        data = _set(data, f"remote.{name}.url", url)
        return _set(data, f"remote.{name}.fetch", f"+refs/heads/*:refs/remotes/{name}/*")

    _change(repo, edit)


@contextmanager
def locked_upstream(repo, branch, remote, name):
    """Lock the config and yield save(), which makes `branch` follow the branch `name` of
    `remote` and returns Git's line about it. All that a bad config can cause happens before
    the yield; without the call nothing changes."""
    with locked(repo / "config") as replace:
        old = _load(repo)
        new = _set(old, f"branch.{branch}.remote", remote)
        new = _set(new, f"branch.{branch}.merge", f"refs/heads/{name}")

        def save():
            if new != old:
                replace(new)
            return f"branch '{branch}' set up to track '{remote}/{name}'."

        yield save


def set_upstream(repo, branch, remote, name):
    """Make `branch` follow the branch `name` of `remote`; return Git's line about it."""
    with locked_upstream(repo, branch, remote, name) as save:
        return save()
