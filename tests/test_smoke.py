"""M0 smoke tests: the test runner, the tgit entry point and the Git oracle all work."""

import importlib.metadata
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

EMPTY_TREE = b"0000000042cb6eb9a060e54bf8d69288fbee4904"


def find_tgit():
    # The console script is installed next to the venv's python (.venv\Scripts\tgit.exe).
    exe = shutil.which("tgit", path=str(Path(sys.executable).parent))
    assert exe, "tgit command not installed; run: .\\.venv\\Scripts\\python -m pip install -e .[dev]"
    return exe


# --- tgit entry point ---------------------------------------------------------


def test_tgit_version_runs():
    import tgit

    out = subprocess.run([find_tgit(), "--version"], capture_output=True, check=True).stdout
    assert out.strip() == f"tgit {tgit.__version__}".encode()
    assert tgit.__version__ == importlib.metadata.version("tinyforge")


def test_tgit_without_arguments_prints_usage_and_exits_1():
    # Real git with no arguments prints usage and exits 1.
    r = subprocess.run([find_tgit()], capture_output=True, check=False)
    assert r.returncode == 1
    assert b"usage: tgit" in r.stdout + r.stderr


def test_python_dash_m_tgit_prints_version():
    import tgit

    r = subprocess.run([sys.executable, "-m", "tgit", "--version"], capture_output=True, check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == f"tgit {tgit.__version__}".encode()


# --- the Git oracle -----------------------------------------------------------


def test_git_oracle_is_reachable(git, scratch):
    assert git("--version", cwd=scratch).startswith(b"git version")


def test_git_hashes_known_blob(git, scratch):
    f = scratch / "hello.txt"
    f.write_bytes(b"hello\n")  # binary write: no newline translation on Windows
    assert git("hash-object", "--no-filters", str(f), cwd=scratch).strip() == b"ce013625030ba8dba906f756967f9e9ca394464a"


def test_oracle_ignores_machine_config(git, scratch):
    # Only our own -c flags may appear: no system, global or local config leaks in.
    lines = git("config", "--list", "--show-scope", cwd=scratch).splitlines()
    assert lines and all(line.startswith(b"command\t") for line in lines), lines


def test_oracle_commit_hash_is_deterministic(git, scratch):
    git("init", "-q", cwd=scratch)
    tree = git("write-tree", cwd=scratch).strip()
    assert tree == EMPTY_TREE
    commit = git("commit-tree", "-m", "m", tree.decode(), cwd=scratch).strip()
    assert commit == b"c85fe636158aa6388393452370785e44b0f6f668"


def test_oracle_raises_on_git_error(git, scratch):
    git("init", "-q", cwd=scratch)  # so the error is the bad object, not "not a repository"
    with pytest.raises(RuntimeError, match="Not a valid object name"):
        git("cat-file", "-p", "deadbeef", cwd=scratch)
