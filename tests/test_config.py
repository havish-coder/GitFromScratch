"""M5: `.tgit/config`, `tgit config`, and identity from the config, against real Git.

Git's answers for each table are computed once per module, in parallel. No test here may
see this computer's user name: Git always runs with user.useConfigOnly and no GIT_*.
"""

import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tgit.cli import main
from tgit.objects import write_tree
from tgit.repo import TgitError, init

DATES = {
    "GIT_AUTHOR_DATE": "1700000000 +0000",
    "GIT_COMMITTER_DATE": "1700000000 +0000",
}
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
CORE = b"[core]\n\trepositoryformatversion = 0\n\tbare = false\n"


def who(prefix, name, email):
    return {f"GIT_{prefix}_NAME": name, f"GIT_{prefix}_EMAIL": email}


ENV_ALL = {**who("AUTHOR", "Ada", "ada@example.com"), **who("COMMITTER", "Bea", "bea@example.com")}


def real_git(home, *args, cwd, env=None, check=True):
    """Git with no GIT_*, no EMAIL, no system or global config, and no guessed identity."""
    full = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("GIT_") and k.upper() != "EMAIL"
    }
    full.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    full.update(HOME=str(home), USERPROFILE=str(home), **DATES)
    full.update(env or {})
    command = ["git", "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main"]
    command += ["-c", "user.useConfigOnly=true", *args]
    result = subprocess.run(command, cwd=cwd, env=full, capture_output=True, check=False)
    if check and result.returncode:
        raise RuntimeError(f"git {args} failed: {result.stderr.decode(errors='replace')}")
    return result


def parallel(function, items):
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(function, items))


def maybe_bytes(path):
    return path.read_bytes() if path.exists() else None


def put(path, data):
    """Make `path` hold `data`; None means there is no file."""
    if data is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(data)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    """tgit runs in-process, so this process must have no identity either."""
    for key in list(os.environ):
        if key.upper().startswith("GIT_") or key.upper() == "EMAIL":
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


@pytest.fixture
def config():
    from tgit import config

    return config


@pytest.fixture
def repo(scratch):
    return init(scratch)


@pytest.fixture
def git(scratch, tmp_path):
    def run(*args, **kwargs):
        kwargs.setdefault("cwd", scratch)
        return real_git(tmp_path, *args, **kwargs)

    return run


@pytest.fixture
def tgit(monkeypatch, capsysbinary):
    """Run tgit in-process: tgit(cwd, *args) -> (exit code, stdout, stderr)."""

    def run(cwd, *args):
        monkeypatch.chdir(cwd)
        capsysbinary.readouterr()
        try:
            code = main(list(args))
        except SystemExit as exc:
            code = exc.code
        out, err = capsysbinary.readouterr()
        return code or 0, out, err

    return run


def ok(result):
    code, out, err = result
    assert code == 0, err
    return out


def assert_fatal(result, *names):
    code, out, err = result
    assert code == 128 and err.startswith(b"fatal: ") and out == b"", result
    for name in names:
        assert name.encode() in err, err


# --- reading -------------------------------------------------------------------

B = b"[a]\n"
READING = {
    "plain": B + b"\tk = v\n",
    "bare key": B + b"k\nj = 1\n",
    "empty value": B + b"k =\n",
    "no spaces": B + b"k=v\n",
    "trailing space": B + b"k = v  \t \n",
    "inner space": B + b"k = v  \t w\n",
    "comment hash": B + b"k = v # c\n",
    "comment semicolon": B + b"k = v;c\n",
    "hash in quotes": B + b'k = "v # c" ; d\n',
    "quoted space": B + b'k = "  v  "  \n',
    "partial quotes": B + b'k = a" b "c\n',
    "escapes": B + b'k = a\\tb\\nc\\\\d\\"e\\bf\n',
    "continued": B + b"k = a\\\n  b\n",
    "continued in quotes": B + b'k = "a\\\n  b"\n',
    "continued CRLF": B + b"k = a\\\r\n  b\r\n",
    "continued in comment": B + b"k = a # c\\\nj = 2\n",
    "CRLF": b"[a]\r\nk = v\r\nj\r\n",
    "lone CR": B + b"k = a\rb\n",
    "CR at end of file": B + b"k = v\r",
    "no final newline": B + b"k = v",
    "header and key": b"[a] k = v\n",
    "header and key tight": b"[a]k=v\n",
    "two headers": b"[a][b]k=v\n",
    "mixed case": b"[AbC]\nKeY = VaL\n",
    "subsection": b'[A "B.c"]\nK = v\n',
    "subsection escapes": b'[a "x\\"y\\\\z\\t"]\nk = v\n',
    "subsection quote": b'[remote "q\\"q"]\nurl = v\n',
    "subsection backslash": b'[remote "b\\\\s"]\nurl = v\n',
    "subsection dots": b'[branch "feature/a.b.c"]\nmerge = v\n',
    "subsection non-English": '[remote "Zoë дом"]\nurl = é\n'.encode(),
    "legacy dot": b"[a.B.C]\nk = v\n",
    "space before subsection": b'[a \t "b"]\nk=v\n',
    "empty subsection": b'[a ""]\nk=v\n',
    "digits and hyphens": b"[a-1.2]\nk-2x = v\n",
    "comment lines": b"# x\n; y\n\n  # z\n[a] # hdr\n k = v\n",
    "only a comment as value": B + b"k = # c\n",
    "BOM": b"\xef\xbb\xbf[a]\nk = v\n",
    "empty file": b"",
    "twice": B + b"k = 1\nk = 2\n",
    "twice in two sections": B + b"k = 1\n[b]\nx = 1\n[A]\nK = 2\n",
    "space before equals": B + b"k \t = v\n",
    "single quotes": B + b"k = 'v'\n",
    "equals in value": B + b"k = a = b\n",
    "form feed": B + b"k = \x0cv\x0b\n",
    "utf8": B + "k = é\n".encode(),
    "quoted empty": B + b'k = ""\n',
    "backslash at end of file": B + b"k = a\\",
    "value on next line": B + b"k = \\\n  b\n",
    "space before continuation": B + b"k = a  \\\n  b\n",
    "latin-1 in comment": b"# caf\xe9\n" + B + b"k = v ; \xe9\n",
    "bad: bare key with hash": B + b"k # c\n",
    "bad: bare key with semicolon": B + b"j = 1\nk;c\n",
    "bad: unclosed header": b"[a\nk = v\n",
    "bad: unclosed quote": B + b'k = "v\n',
    "bad: escape": B + b"k = a\\qb\n",
    "bad: key starts with digit": B + b"1k = v\n",
    "bad: underscore in key": B + b"k_x = v\n",
    "bad: space in key": B + b"k x = v\n",
    "bad: space in header": b"[ a ]\nk=v\n",
    "bad: underscore in header": b"[a_b]\nk=v\n",
    "bad: subsection not closed": b'[a "b]\nk=v\n',
    "bad: subsection not quoted": b"[a b]\nk=v\n",
    "bad: empty header": b"[]\nk=v\n",
    "bad: junk after good lines": B + b"k = v\n???\n",
}


def compute_reads(folder):
    """{case: (exit code, {key: value bytes, or None for a key without =})}"""

    def read(item):
        number, (title, data) = item
        path = folder / f"c{number}"
        path.write_bytes(data)
        result = real_git(folder, "config", "--file", str(path), "--list", "-z", cwd=folder, check=False)
        found = {}
        for entry in result.stdout.split(b"\0")[:-1]:
            key, equals, value = entry.partition(b"\n")
            found[key.decode()] = value if equals else None  # the last one wins
        return title, (result.returncode, found)

    return dict(parallel(read, enumerate(READING.items())))


@pytest.mark.parametrize("title", READING)
def test_get_reads_a_file_as_git_does(config, repo, git_reads, title):
    (repo / "config").write_bytes(READING[title])
    code, expected = git_reads[title]
    assert (code != 0) == title.startswith("bad:")
    if code:
        for key in ("a.k", "a.j", "zz.zz"):
            with pytest.raises(TgitError):
                config.get(repo, key)
        return
    for key, value in expected.items():
        if value is None:
            with pytest.raises(TgitError):
                config.get(repo, key)
        else:
            assert config.get(repo, key) == value.decode(), key
    assert config.get(repo, "a.missing") is None


LOOKUPS = [
    (b"[a]\nk = v\n", "A.K"),
    (b'[remote "Origin"]\nurl = v\n', "REMOTE.Origin.URL"),
    (b'[remote "Origin"]\nurl = v\n', "remote.origin.url"),
    (b"[a.B.C]\nk = v\n", "a.b.c.k"),
    (b"[a.B.C]\nk = v\n", "a.B.C.k"),
    (b'[a "b"]\nk = v\n', "a.k"),
    (b"[a]\nk = v\n", "a.b.k"),
    (b'[a ""]\nk = v\n', "a..k"),
    (b'[a ""]\nk = v\n', "a.k"),
]


def test_key_case_rules_are_gits(config, repo, git, scratch):
    def ask(item):
        number, (data, key) = item
        (scratch / f"c{number}").write_bytes(data)
        return git("config", "--file", f"c{number}", "--get", key, check=False)

    for (data, key), result in zip(LOOKUPS, parallel(ask, enumerate(LOOKUPS))):
        (repo / "config").write_bytes(data)
        assert result.returncode in (0, 1), result.stderr
        expected = None if result.returncode else result.stdout[:-1].decode()
        assert config.get(repo, key) == expected, (data, key)


def test_no_config_file_is_an_empty_one(config, repo):
    assert config.get(repo, "user.name") is None
    assert config.remotes(repo) == {}
    assert config.upstream(repo, "main") is None
    assert not (repo / "config").exists()


@pytest.mark.parametrize(
    "data",
    [
        b"k = v\n",  # Git reads a key before any section; tgit refuses
        b"[a]\nk = a\x00b\n",  # Git cuts the value at the NUL; tgit refuses
        b"[a]\nk = v\n# \x00\n",
        b"[include]\n\tpath = other\n[a]\nk = v\n",
        b'[a]\nk = v\n[includeIf "gitdir:~/x/"]\n\tpath = other\n',
        b"[a]\nk = v\n[Include]\n",
    ],
    ids=["no-section", "nul-in-value", "nul-in-comment", "include", "includeif", "Include"],
)
def test_get_refuses_what_tgit_does_not_support(config, repo, data):
    (repo / "config").write_bytes(data)
    with pytest.raises(TgitError):
        config.get(repo, "a.k")


def test_value_that_is_not_utf8_fails_only_when_asked_for(config, repo):
    (repo / "config").write_bytes(b"[a]\nk = caf\xe9\nj = ok\n")
    assert config.get(repo, "a.j") == "ok"
    with pytest.raises((TgitError, UnicodeError)):
        config.get(repo, "a.k")


# --- writing -------------------------------------------------------------------

VALUES = [
    "Ada Lovelace",
    "in  ner",
    "  lead",
    "trail  ",
    " ",
    '"quoted"',
    'a"b',
    "#hash",
    "a;b",
    "back\\slash\\",
    "\ttab\t",
    "a\tb",
    "Zoë Дмитрий 山",
    "",
    "=",
    "a = b",
    "[x]",
    "a\rb",
    "end\r",
    "line\nline",
    "bell\x07 back\x08",
]
STARTS = {
    "no file": None,
    "empty file": b"",
    "section exists": b"[user]\n\temail = e\n[core]\n\tx = 1\n",
    "section twice": b"[user]\n\temail = e\n[core]\n\tx = 1\n[user]\n\tother = o\n[z]\n\ty = 1\n",
    "no final newline": b"[core]\n\tx = 1",
    "section without final newline": b"[user]\n\temail = e",
    "key with comment": b"# c\n[user]\n  name = old ; note\n\temail = e\n",
    "header and key": b"[user] name = a\n",
    "header and other key": b"[user] email = a\n",
    "upper case section": b"[USER]\n\tName = a\n",
    "CRLF": b"[user]\r\n\temail = e\r\n[core]\r\n\tx = 1\r\n",
    "CRLF key exists": b"[user]\r\n\tname = a\r\n\temail = e\r\n",
    "comment before next section": b"[user]\n\temail = e\n\n# about core\n[core]\n\tx = 1\n",
    "empty section": b"[user]\n[core]\n",
    "unknown lines": b'# top\n[x "Y"]\n\tweird\n\tz = "q" # c\n\n; end\n',
    "continued old value": b"[user]\n\tname = a\\\n b\n\temail = e\n",
    "latin-1": b"# caf\xe9\n[a]\n\tk = \xe9\n",
    "BOM": b"\xef\xbb\xbf[user]\n\temail = e\n",
}


def compute_writes(folder):
    """{(start, value): (Git's new file, what Git then reads)}"""

    def write(item):
        number, (start, value) = item
        path = folder / f"c{number}"
        put(path, STARTS[start])
        real_git(folder, "config", "--file", str(path), "user.name", value, cwd=folder)
        data = path.read_bytes()
        if start != "no file":
            return (start, value), (data, value.encode())
        read = real_git(folder, "config", "--file", str(path), "--get", "user.name", cwd=folder)
        return (start, value), (data, read.stdout[:-1])

    cases = [(start, value) for start in STARTS for value in ("plain", "  # odd\t")]
    cases += [(start, value) for start in ("no file", "section exists") for value in VALUES]
    return dict(parallel(write, enumerate(cases)))


def check_write(config, repo, git_writes, start, value):
    path = repo / "config"
    expected, git_value = git_writes[start, value]
    assert git_value == value.encode()
    put(path, STARTS[start])
    config.set_values(repo, {"user.name": value})
    assert path.read_bytes() == expected, (start, value)
    assert config.get(repo, "user.name") == value, (start, value)


@pytest.mark.parametrize("start", STARTS)
def test_set_writes_gits_bytes_into_any_file(config, repo, git_writes, start):
    for value in ("plain", "  # odd\t"):
        check_write(config, repo, git_writes, start, value)


@pytest.mark.parametrize("value", VALUES, ids=[ascii(v) for v in VALUES])
def test_set_escapes_a_value_as_git_does(config, repo, git_writes, value):
    for start in ("no file", "section exists"):
        check_write(config, repo, git_writes, start, value)


SEVERAL = [
    (None, {"user.name": "Ada", "user.email": "ada@example.com"}),
    (b"[core]\n\tx = 1", {"remote.origin.url": "u", "branch.main.remote": "origin", "remote.origin.fetch": "f"}),
    (b"[user] email = a\n# c\n", {"user.email": "b", "user.name": "n", "a.b": "c"}),
    (None, {"User.NaMe": "V"}),
    (b'[remote "orig"]\n\turl = a\n', {"remote.Orig.url": "b"}),
    (b"[remote.Orig]\n\turl = a\n", {"remote.orig.url": "b"}),
]
SUBSECTIONS = [
    "Or.ig", 'q"q', "b\\s", "a b", " lead ", "a]b", "a#b;c", "t\tt", "é дом", "", "feature/a.b.c",
]
SEVERAL += [(None, {f"remote.{s}.url": "U", f"remote.{s}.fetch": "F"}) for s in SUBSECTIONS]


def compute_several(folder):

    def write(item):
        number, (start, values) = item
        path = folder / f"c{number}"
        put(path, start)
        for key, value in values.items():
            real_git(folder, "config", "--file", str(path), key, value, cwd=folder)
        return path.read_bytes()

    return parallel(write, enumerate(SEVERAL))


def test_several_keys_equal_the_same_git_config_calls(config, repo, git_several):
    for (start, values), expected in zip(SEVERAL, git_several):
        put(repo / "config", start)
        config.set_values(repo, values)
        assert (repo / "config").read_bytes() == expected, values
        for key, value in values.items():
            assert config.get(repo, key) == value, key


def test_several_keys_are_one_replacement_of_the_file(config, repo, monkeypatch):
    replaced = []
    real = os.replace

    def counting(source, target):
        replaced.append(Path(target).name)
        real(source, target)

    monkeypatch.setattr(os, "replace", counting)
    config.set_values(repo, {"user.name": "a", "user.email": "b", "remote.o.url": "u"})
    assert replaced == ["config"]


@pytest.mark.parametrize(
    "data",
    [
        b"[user]\n\tname = a\n\tname = b\n",
        b"[user]\n\tname = a\n[core]\n[USER]\n\tName = b\n",
    ],
    ids=["same-section", "two-sections"],
)
def test_set_refuses_a_key_that_is_there_twice_as_git_does(config, repo, git, data):
    path = repo / "config"
    path.write_bytes(data)
    assert git("config", "--file", str(path), "user.name", "V", check=False).returncode != 0
    assert path.read_bytes() == data
    with pytest.raises(TgitError):
        config.set_values(repo, {"user.email": "e", "user.name": "V"})
    assert path.read_bytes() == data


@pytest.mark.parametrize(
    "values",
    [
        {"remote.a\nb.url": "u"},
        {"remote.a\0b.url": "u"},
        {"user.name": "a\0b"},
        {"user.na_me": "v"},
        {"user.1a": "v"},
        {"name": "v"},
    ],
    ids=["newline-subsection", "nul-subsection", "nul-value", "underscore", "digit", "no-section"],
)
def test_set_refuses_what_cannot_be_written(config, repo, values):
    (repo / "config").write_bytes(b"[core]\n\tx = 1\n")
    with pytest.raises(TgitError):
        config.set_values(repo, {"user.email": "e", **values})
    assert (repo / "config").read_bytes() == b"[core]\n\tx = 1\n"


def test_set_leaves_a_file_it_cannot_parse(config, repo):
    (repo / "config").write_bytes(b"[user\n")
    with pytest.raises(TgitError):
        config.set_values(repo, {"user.name": "v"})
    assert (repo / "config").read_bytes() == b"[user\n"


# --- drop_section --------------------------------------------------------------

DROPS = [
    (b'[core]\n\tx = 1\n[branch "x"]\n\tremote = o\n\tmerge = refs/heads/x\n', "x"),
    (b'# c\n[branch "x"]\n\tremote = o\n\n# d\n[core]\n\ty = 1\n[branch "x"]\n\tm = 2\n[z] a = 1\n', "x"),
    (b'[a]\n\tweird\n; keep\n[branch "X"]\n\ta = 1\n[branch "x"] a = 2\n[branch "x.y"]\n\ta = 3\n', "x"),
    (b'[branch "x"]\r\n\ta = 1\r\n[core]\r\n\ty = 1\r\n', "x"),
    (b'[BRANCH "x"]\n\ta = 1\n[branch]\n\tb = 2\n', "x"),  # Git keeps it: exact case here
    (b"[branch.x]\n\ta = 1\n[core]\n\ty = 1\n", "x"),
    (b'[branch "x"]\n\ta = 1\n', "x"),
    (b'[branch "f/a.b \\"q\\""]\n\ta = 1\n[core]\n\ty = 1', 'f/a.b "q"'),
    (b'[core]\n\ty = 1\n[branch "other"]\n\ta = 1\n', "x"),  # not there
]


def compute_drops(folder):

    def drop(item):
        number, (start, name) = item
        path = folder / f"c{number}"
        path.write_bytes(start)
        args = ("config", "--file", str(path), "--remove-section", f"branch.{name}")
        result = real_git(folder, *args, cwd=folder, check=False)
        if result.returncode:  # no such section: tgit changes nothing
            assert b"no such section" in result.stderr, result.stderr
        return path.read_bytes()

    return parallel(drop, enumerate(DROPS))


def test_drop_section_equals_git_remove_section(config, repo, git_drops):
    for (start, name), expected in zip(DROPS, git_drops):
        (repo / "config").write_bytes(start)
        config.drop_section(repo, "branch", name)
        assert (repo / "config").read_bytes() == expected, start


def test_drop_section_removes_a_continued_value_whole(config, repo):
    """By hand: Git 2.56 takes the continuation line for a header and leaves it behind,
    which gives a file that Git itself can't read."""
    (repo / "config").write_bytes(b'[branch "x"]\n\ta = long\\\n[not a header]\n[z]\n\tb = 1\n')
    config.drop_section(repo, "branch", "x")
    assert (repo / "config").read_bytes() == b"[z]\n\tb = 1\n"


def test_drop_section_without_a_file_is_no_change(config, repo):
    config.drop_section(repo, "branch", "x")
    assert not maybe_bytes(repo / "config")


# --- remotes -------------------------------------------------------------------

ADD_STARTS = [
    None,
    b"",
    CORE,
    b"[core]\n\tx = 1",
    b'# c\n[remote "other"]\n\turl = u\n[user]\n\tname = n\n',
]
ADDS = [(start, "origin", "http://127.0.0.1:8000/ada/shop") for start in ADD_STARTS]
ADDS += [
    (CORE, "up.stream", "https://host/a b#c;d"),
    (CORE, "my_remote", "C:\\Users\\x\\repo"),
    (CORE, "Zoë", "../дом/repo "),
]


def compute_adds(folder):

    def add(item):
        number, (start, name, url) = item
        twin = folder / f"c{number}"
        twin.mkdir()
        real_git(folder, "init", "-q", cwd=twin)
        put(twin / ".git" / "config", start)
        real_git(folder, "remote", "add", name, url, cwd=twin)
        return (twin / ".git" / "config").read_bytes()

    return parallel(add, enumerate(ADDS))


def test_add_remote_writes_what_git_remote_add_writes(config, repo, git_adds):
    for (start, name, url), expected in zip(ADDS, git_adds):
        put(repo / "config", start)
        config.add_remote(repo, name, url)
        assert (repo / "config").read_bytes() == expected, (start, name, url)
        assert config.remotes(repo)[name] == url


TAKEN = b'[remote "origin"]\n\turl = u\n'


@pytest.mark.parametrize(
    "name", ["origin", "Origin", "a/b", "-x", "", "..", "HEAD", "con", "a\nb"], ids=ascii
)
def test_add_remote_refuses_a_name(config, repo, name):
    (repo / "config").write_bytes(TAKEN)
    with pytest.raises(TgitError):
        config.add_remote(repo, name, "http://host/r")
    assert (repo / "config").read_bytes() == TAKEN


@pytest.mark.parametrize(
    "url",
    [
        "",
        "a\nb",
        "a\rb",
        "a\tb",
        "a\x1bb",
        "a\0b",
        "http://ada:s3cr3t@host/r",
        "https://s3cr3t@host/r",
        "HTTPS://ada:s3cr3t@host/r",
    ],
    ids=ascii,
)
def test_add_remote_refuses_a_url(config, repo, url):
    (repo / "config").write_bytes(TAKEN)
    with pytest.raises(TgitError) as caught:
        config.add_remote(repo, "two", url)
    assert "s3cr3t" not in str(caught.value)
    assert (repo / "config").read_bytes() == TAKEN


def test_remotes_lists_every_remote_sorted(config, repo, git):
    path = repo / "config"
    path.write_bytes(
        b'[remote "zed"]\n\turl = 1\n[core]\n\tx = 1\n[Remote "Up.stream"]\n\tURL = 2\n'
        b'[remote "bare"]\n\tfetch = f\n[remote "zed"]\n\turl = 3\n[remote]\n\tpushDefault = zed\n'
    )
    listed = git("config", "--file", str(path), "--list", "-z").stdout
    assert b"remote.zed.url\n3\0" in listed and b"remote.Up.stream.url\n2\0" in listed
    found = config.remotes(repo)
    assert list(found.items()) == [("Up.stream", "2"), ("bare", None), ("zed", "3")]


# --- upstream ------------------------------------------------------------------

TRACKED = [("main", "main"), ("feature/a.b", "dev/x")]


def compute_upstream(folder):
    """The config before and after each real `git branch --set-upstream-to`."""
    env = who("AUTHOR", "Ada", "ada@example.com") | who("COMMITTER", "Ada", "ada@example.com")

    def run(*args):
        return real_git(folder, *args, cwd=folder, env=env).stdout.decode().strip()

    run("init", "-q")
    run("remote", "add", "origin", "http://host/r")
    oid = run("commit-tree", EMPTY_TREE, "-m", "m")
    run("update-ref", "refs/heads/main", oid)
    run("update-ref", "refs/heads/feature/a.b", oid)
    states = [(folder / ".git" / "config").read_bytes()]
    for local, remote in TRACKED:
        run("update-ref", f"refs/remotes/origin/{remote}", oid)
        run("branch", f"--set-upstream-to=origin/{remote}", local)
        states.append((folder / ".git" / "config").read_bytes())
    return states


def test_upstream_reads_what_git_wrote(config, repo, git_upstream):
    (repo / "config").write_bytes(git_upstream[-1])
    for local, remote in TRACKED:
        assert config.upstream(repo, local) == ("origin", remote)
    assert config.upstream(repo, "other") is None


def test_set_upstream_writes_what_git_writes(config, repo, git_upstream):
    (repo / "config").write_bytes(git_upstream[0])
    for (local, remote), expected in zip(TRACKED, git_upstream[1:]):
        config.set_upstream(repo, local, "origin", remote)
        assert (repo / "config").read_bytes() == expected


@pytest.mark.parametrize("line", [b"remote = origin", b"merge = refs/heads/main"])
def test_upstream_needs_both_keys(config, repo, line):
    (repo / "config").write_bytes(b'[branch "main"]\n\t%s\n' % line)
    assert config.upstream(repo, "main") is None


@pytest.mark.parametrize("merge", [b"main", b"refs/tags/v1", b"refs/remotes/origin/main"])
def test_upstream_refuses_a_merge_value_that_is_not_a_branch(config, repo, merge):
    (repo / "config").write_bytes(b'[branch "main"]\n\tremote = origin\n\tmerge = %s\n' % merge)
    with pytest.raises(TgitError):
        config.upstream(repo, "main")


# --- safety --------------------------------------------------------------------

OLD = b'[branch "x"]\n\tremote = o\n'


@pytest.mark.parametrize(
    "change",
    [
        lambda c, r: c.set_values(r, {"user.name": "v"}),
        lambda c, r: c.drop_section(r, "branch", "x"),
        lambda c, r: c.add_remote(r, "origin", "http://host/r"),
        lambda c, r: c.set_upstream(r, "main", "origin", "main"),
    ],
    ids=["set_values", "drop_section", "add_remote", "set_upstream"],
)
def test_a_held_lock_stops_every_change(config, repo, change):
    (repo / "config").write_bytes(OLD)
    (repo / "config.lock").write_bytes(b"theirs")
    with pytest.raises(TgitError):
        change(config, repo)
    assert (repo / "config").read_bytes() == OLD
    assert (repo / "config.lock").read_bytes() == b"theirs"


def test_a_failed_rename_keeps_the_old_file_and_no_lock(config, repo, monkeypatch):
    (repo / "config").write_bytes(OLD)

    def fail(source, target):
        raise OSError("disk broke")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises((OSError, TgitError)):
        config.set_values(repo, {"user.name": "v"})
    assert (repo / "config").read_bytes() == OLD
    assert not (repo / "config.lock").exists()


def test_two_writers_at_once_never_lose_a_key(config, repo, monkeypatch):
    real = Path.read_bytes

    def slow_read(path):
        data = real(path)
        if path.name == "config":  # widens the gap between reading and replacing
            time.sleep(0.02)
        return data

    monkeypatch.setattr(Path, "read_bytes", slow_read)
    for _ in range(5):
        (repo / "config").write_bytes(b"[core]\n\tx = 1\n")
        barrier = threading.Barrier(2)
        written, errors = [], []

        def write(key):
            barrier.wait()
            try:
                config.set_values(repo, {key: "v"})
                written.append(key)
            except TgitError:
                pass
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=write, args=(k,)) for k in ("user.name", "user.email")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors and written
        for key in written:
            assert config.get(repo, key) == "v", written
        assert not (repo / "config.lock").exists()


# --- tgit config ---------------------------------------------------------------


def test_config_command_sets_and_prints_as_git(scratch, repo, tgit, git, tmp_path):
    twin = tmp_path / "twin.cfg"
    for key, value in [("user.name", "Zoë  Дмитрий"), ("User.Email", "a@example.com"), ("user.name", "")]:
        assert ok(tgit(scratch, "config", key, value)) == b""
        git("config", "--file", str(twin), key, value)
        assert (repo / "config").read_bytes() == twin.read_bytes()
        expected = git("config", "--file", str(twin), "--get", key).stdout
        assert ok(tgit(scratch, "config", key)) == expected == value.encode() + b"\n"


def test_config_command_prints_any_key_from_a_subfolder(scratch, repo, tgit):
    (repo / "config").write_bytes(b'[remote "origin"]\n\turl = http://host/r\n')
    (scratch / "sub").mkdir()
    assert ok(tgit(scratch / "sub", "config", "remote.origin.url")) == b"http://host/r\n"


def test_config_command_exits_1_quietly_for_a_missing_key(scratch, repo, tgit):
    assert tgit(scratch, "config", "user.name") == (1, b"", b"")


@pytest.mark.parametrize("key", ["remote.origin.url", "core.autocrlf", "user.nick", "author.name"])
def test_config_command_sets_only_name_and_email(scratch, repo, tgit, key):
    assert_fatal(tgit(scratch, "config", key, "v"), "user.name", "user.email")
    assert not (repo / "config").exists()


@pytest.mark.parametrize("args", [["user.na_me"], ["name"], ["user.1a"], ["user.na_me", "v"], ["name", "v"]])
def test_config_command_refuses_a_bad_key(scratch, repo, tgit, args):
    assert_fatal(tgit(scratch, "config", *args))
    assert not (repo / "config").exists()


@pytest.mark.parametrize("args", [["user.name"], ["user.name", "v"]])
def test_config_command_outside_a_repo_is_fatal(scratch, tgit, args):
    assert_fatal(tgit(scratch, "config", *args))


# --- identity: the same commit hash as Git -------------------------------------


def user(name="Cfg Name", email="cfg@example.org"):
    return f'[user]\n\tname = "{name}"\n\temail = "{email}"\n'.encode()


EXTRA = (
    b"[author]\n\tname = X\n\temail = x@example.org\n"
    b"[committer]\n\tname = Y\n\temail = y@example.org\n"
)
NAMES = {"GIT_AUTHOR_NAME": "Ada", "GIT_COMMITTER_NAME": "Bea"}
EMAILS = {"GIT_AUTHOR_EMAIL": "ada@example.com", "GIT_COMMITTER_EMAIL": "bea@example.com"}
IDENTITIES = {
    "environment wins over config": (ENV_ALL, user()),
    "only config": ({}, user()),
    "author from environment": (who("AUTHOR", "Ada", "ada@example.com"), user()),
    "committer from environment": (who("COMMITTER", "Bea", "bea@example.com"), user()),
    "names from environment": (NAMES, user()),
    "emails from environment": (EMAILS, user()),
    "config value is trimmed": ({}, user(" .,;:' Ada L. ';:,. ", " <<ada@example.org>>, ")),
    "non-English names": (who("COMMITTER", "Дмитрий 山", "d@example.com"), user("Zoë Ångström")),
    "last value wins": ({}, user("old") + b"[USER]\n\tNAME = new\n"),
    "author.* unused with variables": (ENV_ALL, user() + EXTRA),
    "author.* unused for set fields": (
        who("AUTHOR", "Ada", "ada@example.com"),
        user() + b"[author]\n\tname = X\n\temail = x@example.org\n",
    ),
}


def compute_commits(folder):

    def commit(item):
        number, (title, (env, data)) = item
        twin = folder / f"c{number}"
        twin.mkdir()
        real_git(folder, "init", "-q", cwd=twin)
        put(twin / ".git" / "config", CORE + data)
        result = real_git(folder, "commit-tree", EMPTY_TREE, "-m", "m", cwd=twin, env=env)
        return title, result.stdout

    return dict(parallel(commit, enumerate(IDENTITIES.items())))


def commit_tree(tgit, scratch, repo, monkeypatch, env, data):
    assert write_tree(repo, {}) == EMPTY_TREE
    put(repo / "config", data)
    for key, value in {**DATES, **env}.items():
        monkeypatch.setenv(key, value)
    return tgit(scratch, "commit-tree", EMPTY_TREE, "-m", "m")


@pytest.mark.parametrize("title", IDENTITIES)
def test_commit_hash_with_identity_matches_git(
    scratch, repo, tgit, monkeypatch, git_commits, title
):
    env, data = IDENTITIES[title]
    assert ok(commit_tree(tgit, scratch, repo, monkeypatch, env, data)) == git_commits[title]


def stored(repo):
    return sorted(p.name for p in (repo / "objects").rglob("*") if p.is_file())


def assert_no_commit(tgit, scratch, repo, monkeypatch, env, data, *names):
    write_tree(repo, {})
    before = stored(repo)
    result = commit_tree(tgit, scratch, repo, monkeypatch, env, data)
    assert_fatal(result, *names)
    assert stored(repo) == before
    return result[2]


@pytest.mark.parametrize("variable", list(ENV_ALL))
def test_an_empty_variable_is_an_error_although_config_has_one(
    scratch, repo, tgit, monkeypatch, variable
):
    env = {**ENV_ALL, variable: ""}
    assert_no_commit(tgit, scratch, repo, monkeypatch, env, user(), variable)


@pytest.mark.parametrize(
    "data, key",
    [
        (None, "user.name"),
        (b"[user]\n\temail = e@example.org\n", "user.name"),
        (b"[user]\n\tname = n\n", "user.email"),
    ],
    ids=["nothing", "no-name", "no-email"],
)
def test_missing_identity_names_the_command(scratch, repo, tgit, monkeypatch, data, key):
    assert_no_commit(tgit, scratch, repo, monkeypatch, {}, data, f"tgit config {key}")


@pytest.mark.parametrize(
    "name, email, key",
    [
        ("A<da", "a@example.org", "user.name"),
        ("A>da", "a@example.org", "user.name"),
        ("A\\nda", "a@example.org", "user.name"),
        ("Ada", "a>b@example.org", "user.email"),
        ("Ada", "a\\nb@example.org", "user.email"),
        ("", "a@example.org", "user.name"),
        (",;:", "a@example.org", "user.name"),
    ],
    ids=ascii,
)
def test_bad_config_identity_names_the_key(scratch, repo, tgit, monkeypatch, name, email, key):
    data = user(name, email)
    err = assert_no_commit(tgit, scratch, repo, monkeypatch, {}, data, key)
    assert b"GIT_" not in err


@pytest.mark.parametrize("key", ["author.name", "author.email", "committer.name", "committer.email"])
def test_a_commit_that_needs_author_or_committer_config_is_refused(
    scratch, repo, tgit, monkeypatch, key
):
    section, name = key.split(".")
    data = user() + f"[{section}]\n\t{name} = other\n".encode()
    assert_no_commit(tgit, scratch, repo, monkeypatch, {}, data, key)


# --- identity: commit and merge ------------------------------------------------


@pytest.fixture(scope="module")
def git_answers(tmp_path_factory):
    """Every table of Git's answers, computed side by side."""
    tables = [compute_reads, compute_writes, compute_several, compute_drops, compute_adds, compute_upstream, compute_commits]
    with ThreadPoolExecutor(len(tables)) as pool:
        jobs = {
            f.__name__.removeprefix("compute_"): pool.submit(f, tmp_path_factory.mktemp(f.__name__))
            for f in tables
        }
        return {name: job.result() for name, job in jobs.items()}


@pytest.fixture(scope="module")
def git_reads(git_answers):
    return git_answers["reads"]


@pytest.fixture(scope="module")
def git_writes(git_answers):
    return git_answers["writes"]


@pytest.fixture(scope="module")
def git_several(git_answers):
    return git_answers["several"]


@pytest.fixture(scope="module")
def git_drops(git_answers):
    return git_answers["drops"]


@pytest.fixture(scope="module")
def git_adds(git_answers):
    return git_answers["adds"]


@pytest.fixture(scope="module")
def git_upstream(git_answers):
    return git_answers["upstream"]


@pytest.fixture(scope="module")
def git_commits(git_answers):
    return git_answers["commits"]


class Twins:
    """The same commands on tgit's repo and on Git's."""

    def __init__(self, tgit, git, scratch, tmp_path, monkeypatch):
        self.tgit, self.git, self.root, self.monkeypatch = tgit, git, scratch, monkeypatch
        self.repo = init(scratch)
        self.twin = tmp_path / "twin"
        self.twin.mkdir()
        for key, value in DATES.items():
            monkeypatch.setenv(key, value)

    def both(self, *args, env=None, git=True):
        with self.monkeypatch.context() as patch:
            for key, value in (env or {}).items():
                patch.setenv(key, value)
            ok(self.tgit(self.root, *args))
        if git:
            self.git(*args, cwd=self.twin, env=env)

    def commit_file(self, name, data, env, git=True):
        for folder in (self.root, self.twin):
            (folder / name).write_bytes(data)
        self.both("add", name, git=git)
        self.both("commit", "-m", name, env=env, git=git)

    def diverge(self, git=True):
        self.commit_file("base", b"base\n", ENV_ALL, git)
        self.both("switch", "-c", "side", git=git)
        self.commit_file("side", b"side\n", ENV_ALL, git)
        self.both("switch", "main", git=git)
        self.commit_file("main", b"main\n", ENV_ALL, git)

    def set_config(self, data):
        (self.repo / "config").write_bytes(data)
        (self.twin / ".git" / "config").write_bytes(CORE + data)

    def heads(self):
        ours = (self.repo / "refs" / "heads" / "main").read_bytes()
        return ours, self.git("rev-parse", "main", cwd=self.twin).stdout

    def files(self):
        """Everything but the objects: the working files and all of tgit's state."""
        return {
            p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file() and "objects" not in p.relative_to(self.root).parts
        }


@pytest.fixture
def twins(tgit, git, scratch, tmp_path, monkeypatch):
    return Twins(tgit, git, scratch, tmp_path, monkeypatch)


def test_commit_and_merge_take_identity_from_config(twins):
    twins.git("init", "-q", cwd=twins.twin)
    twins.set_config(user("Zoë", "z@example.org"))
    twins.commit_file("first", b"", env=None)
    ours, theirs = twins.heads()
    assert ours == theirs
    twins.diverge()
    twins.both("merge", "side")
    ours, theirs = twins.heads()
    assert ours == theirs


def test_commit_without_identity_commits_nothing(twins, tgit, scratch):
    (scratch / "f").write_bytes(b"f\n")
    ok(tgit(scratch, "add", "f"))
    before = twins.files()
    assert_fatal(tgit(scratch, "commit", "-m", "m"), "tgit config user.name")
    assert twins.files() == before


def test_merge_without_identity_leaves_no_half_merge(twins, tgit, scratch):
    twins.diverge(git=False)
    before = twins.files()
    assert_fatal(tgit(scratch, "merge", "side"), "tgit config user.name")
    assert twins.files() == before
