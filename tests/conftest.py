"""Shared fixtures: a scratch folder and a helper that runs real Git as our oracle."""

import os
import subprocess

import pytest

# Fixed identity and clock, so commit hashes are the same on every machine and every run.
PINNED = {
    "GIT_AUTHOR_NAME": "Ada",
    "GIT_AUTHOR_EMAIL": "ada@example.com",
    "GIT_AUTHOR_DATE": "1700000000 +0000",
    "GIT_COMMITTER_NAME": "Ada",
    "GIT_COMMITTER_EMAIL": "ada@example.com",
    "GIT_COMMITTER_DATE": "1700000000 +0000",
}


@pytest.fixture
def scratch(tmp_path):
    """An empty folder for one test. pytest deletes old ones automatically."""
    d = tmp_path / "scratch"
    d.mkdir()
    return d


def run_git(*args, cwd, input=None, env=None, check=True):
    """Run real git, isolated from this machine, and return stdout as raw bytes.

    Isolation, and why each step exists:
    - Drop every inherited GIT_* variable: hooks and IDEs may export GIT_DIR etc.
    - GIT_CONFIG_NOSYSTEM: the system gitconfig here sets autocrlf=true, defaultBranch=master.
    - GIT_CONFIG_GLOBAL=devnull: ~/.gitconfig would supply the user's identity.
    - PINNED identity and dates: deterministic commit hashes.
    - -c core.autocrlf=false / init.defaultBranch=main: explicit, whatever the defaults.
    `cwd` is required so the oracle never runs inside the project repo.
    Raises RuntimeError with git's stderr on a non-zero exit.
    check=False returns the CompletedProcess instead, to observe how git fails.
    """
    full_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    full_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, **PINNED)
    full_env["GIT_PROGRESS_DELAY"] = "3600"  # a slow computer makes Git print "Updating files"
    full_env.update(env or {})
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main", *args],
        cwd=cwd,
        input=input,
        env=full_env,
        capture_output=True,
        check=False,
    )
    if not check:
        return result
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({result.returncode}): "
            f"{result.stderr.decode(errors='replace')}"
        )
    return result.stdout


@pytest.fixture
def git():
    """The oracle: call git("hash-object", "--no-filters", path, cwd=scratch)."""
    return run_git
