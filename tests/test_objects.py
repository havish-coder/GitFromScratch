"""M1 piece 1: init, hash-object and cat-file on blobs, checked against real Git.

tgit runs in-process through tgit.cli.main (starting a process is slow on Windows);
two tests at the end run the installed command to check the bytes on a real stdout.
"""

import hashlib
import os
import re
import stat
import subprocess
import zlib

import pytest
from test_smoke import find_tgit

from conftest import run_git
from tgit.cli import main

SAMPLES = {
    "empty": b"",
    "text": b"hello\n",
    "crlf": b"one\r\ntwo\r\n",
    "no-final-newline": b"no newline",
    "binary": b"\0" + bytes(range(256)) + b"\0",
    "one-megabyte": bytes(range(256)) * 4096,
}
HELLO_OID = "ce013625030ba8dba906f756967f9e9ca394464a"  # asserted against git in test_smoke.py
GIT_DIR = "--git-dir=.tgit"


@pytest.fixture(scope="module")
def git_oids(tmp_path_factory):
    """What `git hash-object --no-filters` says for every sample, from one git process."""
    d = tmp_path_factory.mktemp("oracle")
    for name, data in SAMPLES.items():
        (d / name).write_bytes(data)
    out = run_git("hash-object", "--no-filters", *SAMPLES, cwd=d)
    return dict(zip(SAMPLES, out.decode().split()))


@pytest.fixture
def tgit(scratch, monkeypatch, capsysbinary):
    """Run tgit inside `scratch`; returns (exit code, stdout, stderr).

    Only SystemExit is caught: any other exception is a traceback and must fail the test.
    """
    monkeypatch.chdir(scratch)

    def run(*args):
        capsysbinary.readouterr()
        try:
            code = main([str(a) for a in args])
        except SystemExit as e:
            code = e.code
        out, err = capsysbinary.readouterr()
        return code, out, err

    return run


@pytest.fixture
def repo(tgit, scratch):
    code, _, err = tgit("init")
    assert code == 0, err
    return scratch / ".tgit"


def ok(result):
    code, out, err = result
    assert code == 0, err
    return out


def assert_fatal(result):
    code, out, err = result
    assert code == 128, (code, err)
    assert out == b""
    assert err.startswith(b"fatal: "), err
    assert b"Traceback" not in err


def store(tgit, scratch, data, name="f"):
    (scratch / name).write_bytes(data)
    return ok(tgit("hash-object", "-w", name)).decode().strip()


def object_path(repo, oid):
    return repo / "objects" / oid[:2] / oid[2:]


def stored_files(repo):
    """Every file under objects/, as relative posix paths (temp files would show up too)."""
    objects = repo / "objects"
    return sorted(p.relative_to(objects).as_posix() for p in objects.rglob("*") if p.is_file())


def overwrite(path, raw):
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)  # loose objects may be read-only on Windows
    path.write_bytes(raw)


# --- init ---------------------------------------------------------------------


def test_init_creates_head_objects_and_refs_heads(tgit, scratch):
    ok(tgit("init"))
    assert (scratch / ".tgit" / "HEAD").read_bytes() == b"ref: refs/heads/main\n"
    assert (scratch / ".tgit" / "objects").is_dir()
    assert (scratch / ".tgit" / "refs" / "heads").is_dir()


def test_init_again_keeps_objects_and_head(tgit, scratch, repo):
    oid = store(tgit, scratch, b"hello\n")
    (repo / "HEAD").write_bytes(b"ref: refs/heads/other\n")
    before = object_path(repo, oid).read_bytes()
    ok(tgit("init"))
    assert (repo / "HEAD").read_bytes() == b"ref: refs/heads/other\n"
    assert object_path(repo, oid).read_bytes() == before


# --- hash-object --------------------------------------------------------------


@pytest.mark.parametrize("name", SAMPLES)
def test_blob_hash_matches_git(tgit, scratch, git_oids, name):
    (scratch / "f").write_bytes(SAMPLES[name])
    assert ok(tgit("hash-object", "f")) == git_oids[name].encode() + b"\n"


def test_hash_object_without_w_works_outside_a_repo_and_stores_nothing(tgit, scratch):
    (scratch / "f").write_bytes(b"hello\n")
    assert ok(tgit("hash-object", "f")) == HELLO_OID.encode() + b"\n"
    assert not (scratch / ".tgit").exists()


def test_hash_object_without_w_stores_nothing_inside_a_repo(tgit, scratch, repo):
    (scratch / "f").write_bytes(b"hello\n")
    ok(tgit("hash-object", "f"))
    assert stored_files(repo) == []


# --- the object store ---------------------------------------------------------


def test_object_is_stored_zlib_compressed_under_its_hash(tgit, scratch, repo):
    data = SAMPLES["binary"]
    oid = store(tgit, scratch, data)
    raw = zlib.decompress(object_path(repo, oid).read_bytes())
    assert raw == b"blob %d\0" % len(data) + data
    assert hashlib.sha1(raw).hexdigest() == oid


def test_git_reads_blobs_we_write(tgit, scratch, repo, git, git_oids):
    oids = [store(tgit, scratch, data, name) for name, data in SAMPLES.items()]
    assert oids == list(git_oids.values())

    # --batch gives type, size and raw content of all samples in one git process.
    batch = git(GIT_DIR, "cat-file", "--batch", cwd=scratch, input="".join(o + "\n" for o in oids).encode())
    assert batch == b"".join(
        b"%s blob %d\n%s\n" % (oid.encode(), len(data), data) for oid, data in zip(oids, SAMPLES.values())
    )

    binary = git_oids["binary"]
    assert git(GIT_DIR, "cat-file", "-t", binary, cwd=scratch) == b"blob\n"
    assert git(GIT_DIR, "cat-file", "-s", binary, cwd=scratch) == b"%d\n" % len(SAMPLES["binary"])
    assert git(GIT_DIR, "cat-file", "blob", binary, cwd=scratch) == SAMPLES["binary"]
    git(GIT_DIR, "fsck", cwd=scratch)  # raises unless fsck exits 0


def test_we_read_blobs_git_writes(tgit, scratch, repo, git):
    for name, data in SAMPLES.items():
        (scratch / name).write_bytes(data)
    oids = git(GIT_DIR, "hash-object", "-w", "--no-filters", *SAMPLES, cwd=scratch).decode().split()
    for oid, data in zip(oids, SAMPLES.values(), strict=True):
        assert ok(tgit("cat-file", "-t", oid)) == b"blob\n"
        assert ok(tgit("cat-file", "-s", oid)) == b"%d\n" % len(data)
        assert ok(tgit("cat-file", "-p", oid)) == data


def test_write_object_and_read_object_round_trip(repo):
    from tgit.objects import read_object, write_object

    oid = write_object(repo, "blob", b"hello\n")
    assert oid == HELLO_OID
    assert read_object(repo, oid) == ("blob", b"hello\n")


def test_same_content_is_stored_once_and_never_rewritten(tgit, scratch, repo):
    oid = store(tgit, scratch, b"hello\n", "a")
    path = object_path(repo, oid)
    old = 10**18  # backdated (2001), so any rewrite shows up whatever the clock resolution
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)  # Windows refuses utime on a read-only file
    os.utime(path, ns=(old, old))
    inode = path.stat().st_ino

    assert store(tgit, scratch, b"hello\n", "b") == oid
    assert store(tgit, scratch, b"hello\n", "a") == oid
    assert (path.stat().st_mtime_ns, path.stat().st_ino) == (old, inode)
    assert stored_files(repo) == [f"{oid[:2]}/{oid[2:]}"]  # one object, no temp files


def test_one_line_change_stores_a_second_full_copy(tgit, scratch, repo):
    lines = [b"line %d\n" % i for i in range(1000)]
    first = store(tgit, scratch, b"".join(lines))
    lines[500] = b"changed\n"
    changed = b"".join(lines)
    second = store(tgit, scratch, changed)

    assert first != second
    assert stored_files(repo) == sorted(f"{o[:2]}/{o[2:]}" for o in (first, second))
    assert all(re.fullmatch("[0-9a-f]{2}/[0-9a-f]{38}", f) for f in stored_files(repo))
    raw = zlib.decompress(object_path(repo, second).read_bytes())
    assert raw == b"blob %d\0" % len(changed) + changed  # a snapshot, not a diff


def test_commands_find_the_repo_from_a_subfolder(tgit, scratch, repo, monkeypatch):
    sub = scratch / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    oid = store(tgit, sub, b"hello\n")
    assert ok(tgit("cat-file", "-p", oid)) == b"hello\n"
    assert object_path(repo, oid).is_file()
    assert not (sub / ".tgit").exists()


def test_failed_rename_leaves_no_object_and_no_temp_file(tgit, scratch, repo, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("rename failed")

    (scratch / "f").write_bytes(b"hello\n")
    monkeypatch.setattr("tgit.objects.os.replace", fail)
    assert_fatal(tgit("hash-object", "-w", "f"))
    assert stored_files(repo) == []


# --- errors -------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["-t", "-s", "-p"])
def test_cat_file_of_a_missing_object_is_fatal(tgit, repo, flag):
    assert_fatal(tgit("cat-file", flag, "0" * 40))


@pytest.mark.parametrize(
    "bad",
    [
        "ce0136",
        "z" * 40,
        "ab/" + "c" * 37,
        "ab\\" + "c" * 37,
        "..\\" + "c" * 37,
        "../" * 13 + "a",
    ],
    ids=["too-short", "non-hex", "slash", "backslash", "dotdot", "traversal"],
)
def test_cat_file_of_a_malformed_hash_is_fatal(tgit, repo, bad):
    assert_fatal(tgit("cat-file", "-p", bad))


@pytest.mark.parametrize("flags", [[], ["-w"]], ids=["plain", "write"])
def test_hash_object_of_a_missing_file_is_fatal(tgit, repo, flags):
    assert_fatal(tgit("hash-object", *flags, "nope"))
    assert stored_files(repo) == []


@pytest.mark.parametrize(
    "args",
    [["cat-file", "-p", HELLO_OID], ["hash-object", "-w", "f"]],
    ids=["cat-file", "hash-object-w"],
)
def test_command_outside_a_repo_is_fatal(tgit, scratch, args):
    found = [str(p) for p in scratch.parents if (p / ".tgit").exists()]
    assert not found, f"this test needs no .tgit above the scratch folder, found one in {found}"
    (scratch / "f").write_bytes(b"hello\n")
    assert_fatal(tgit(*args))
    assert not (scratch / ".tgit").exists()


# --- corruption ---------------------------------------------------------------

# Each entry turns the good compressed bytes of the b"hello\n" blob into bad ones.
CORRUPTIONS = {
    "garbage": lambda good: b"not zlib at all",
    "truncated": lambda good: good[: len(good) // 2],
    # A well-formed blob of the same length: only rehashing on read can catch it.
    "different-content": lambda good: zlib.compress(b"blob 6\0HELLO\n"),
    "wrong-size": lambda good: zlib.compress(b"blob 99\0hello\n"),
}


@pytest.mark.parametrize("flag", ["-t", "-s", "-p"])
@pytest.mark.parametrize("kind", CORRUPTIONS)
def test_cat_file_rejects_a_corrupt_object(tgit, scratch, repo, kind, flag):
    oid = store(tgit, scratch, b"hello\n")
    path = object_path(repo, oid)
    overwrite(path, CORRUPTIONS[kind](path.read_bytes()))
    assert_fatal(tgit("cat-file", flag, oid))


@pytest.mark.parametrize("flag", ["-t", "-s", "-p"])
def test_cat_file_rejects_a_wrong_size_header_even_when_the_hash_matches(tgit, repo, flag):
    # Filed under the hash of its own bytes, so the rehash passes and only the size check can fail.
    raw = b"blob 99\0hello\n"
    oid = hashlib.sha1(raw).hexdigest()
    path = object_path(repo, oid)
    path.parent.mkdir()
    path.write_bytes(zlib.compress(raw))
    assert_fatal(tgit("cat-file", flag, oid))


def test_tgit_rejects_altered_content_that_git_cat_file_accepts(tgit, scratch, repo, git):
    # ADR-010 #4: git's cat-file trusts the file name; only its fsck rehashes.
    oid = store(tgit, scratch, b"hello\n")
    overwrite(object_path(repo, oid), CORRUPTIONS["different-content"](None))

    assert git(GIT_DIR, "cat-file", "-p", oid, cwd=scratch) == b"HELLO\n"
    fsck = git(GIT_DIR, "fsck", cwd=scratch, check=False)
    assert fsck.returncode != 0
    assert b"hash-path mismatch" in fsck.stderr

    assert_fatal(tgit("cat-file", "-p", oid))


# --- the installed command, on a real Windows stdout --------------------------


def test_installed_tgit_ends_lines_with_lf_only(scratch):
    (scratch / "f").write_bytes(b"hello\n")
    r = subprocess.run([find_tgit(), "hash-object", "f"], cwd=scratch, capture_output=True, check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout == HELLO_OID.encode() + b"\n"


def test_installed_tgit_prints_blob_bytes_unchanged(scratch):
    data = b"lf\ncrlf\r\n\0\xff no final newline"
    (scratch / "f").write_bytes(data)
    exe = find_tgit()
    for args in (["init"], ["hash-object", "-w", "f"]):
        r = subprocess.run([exe, *args], cwd=scratch, capture_output=True, check=False)
        assert r.returncode == 0, r.stderr
    oid = r.stdout.decode().strip()
    r = subprocess.run([exe, "cat-file", "-p", oid], cwd=scratch, capture_output=True, check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout == data
    # -t and -s are text lines, so they must not pick up a \r on Windows either.
    for flag, expected in (("-t", b"blob\n"), ("-s", b"%d\n" % len(data))):
        r = subprocess.run([exe, "cat-file", flag, oid], cwd=scratch, capture_output=True, check=False)
        assert r.returncode == 0, r.stderr
        assert r.stdout == expected
