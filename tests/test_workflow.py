"""The workflow file (docs/contracts/m7.md, sections 1 and 3).

`forge.workflow` is imported inside the helpers, so that a missing module fails each test
on its own and never stops the collection of the whole suite.
"""

import re

import pytest

FULL = b"""\
name: CI
on:
  push:
    branches: [main, "story-*"]
  pull_request:
  schedule:
    - cron: "0 2 * * *"
    - cron: "*/15 * * * 1-5"
  workflow_dispatch:
jobs:
  build:
    image: tinyforge/job
    steps:
      - run: echo build
  test:
    image: python:3.13-slim
    needs: [build]
    steps:
      - run: pytest -q
      - run: |
          echo one
          echo two
"""


def wf():
    from forge import workflow

    return workflow


def read(data, file="ci.yml"):
    return wf().read(data, file)


def doc(on="on: {push: }", jobs=None, extra=""):
    """A small valid file, with one part replaced."""
    if jobs is None:
        jobs = "jobs:\n  test:\n    image: i\n    steps:\n      - run: x\n"
    return f"{extra}{on}\n{jobs}".encode()


def job(body, name="test"):
    """A file whose one job has these lines."""
    lines = "".join(f"    {line}\n" for line in body.split("\n"))
    return doc(jobs=f"jobs:\n  {name}:\n{lines}")


OK_STEPS = "steps:\n  - run: x"


def many_jobs(count):
    return doc(jobs="jobs:\n" + "".join(
        f"  j{n}: {{image: i, steps: [{{run: x}}]}}\n" for n in range(count)
    ))


def padded(size):
    base = doc() + b"#"
    return base + b"a" * (size - len(base))


# --- a good file -----------------------------------------------------------------


def test_full_example():
    w = read(FULL)
    assert w.title == "CI"
    assert list(w.push) == ["main", "story-*"]
    assert w.pull_request
    assert list(w.crons) == ["0 2 * * *", "*/15 * * * 1-5"]
    assert w.manual
    build, test = w.jobs
    assert (build.name, build.image, list(build.needs), list(build.steps)) == (
        "build", "tinyforge/job", [], ["echo build"])
    assert (test.name, test.image, list(test.needs)) == ("test", "python:3.13-slim", ["build"])
    assert list(test.steps) == ["pytest -q", "echo one\necho two\n"]


def test_title_without_name_is_the_file_name():
    assert read(doc(), "nightly.yml").title == "nightly.yml"


@pytest.mark.parametrize("on, push, pull, crons, manual", [
    ("on: {push: }", [], False, [], False),
    ("on: {push: {}}", [], False, [], False),
    ("on: {push: {branches: [main]}}", ["main"], False, [], False),
    ("on: {pull_request: }", None, True, [], False),
    ("on: {schedule: [{cron: '0 2 * * *'}]}", None, False, ["0 2 * * *"], False),
    ("on: {workflow_dispatch: }", None, False, [], True),
], ids=["push", "push-empty-map", "push-branches", "pull_request", "schedule", "manual"])
def test_each_trigger(on, push, pull, crons, manual):
    w = read(doc(on=on))
    assert (None if w.push is None else list(w.push)) == push
    assert bool(w.pull_request) is pull
    assert list(w.crons) == crons
    assert bool(w.manual) is manual


@pytest.mark.parametrize("text", ["3.10", "on", "true", "null", "1_000", "2026-01-01"])
def test_everything_is_read_as_text(text):
    w = read(doc(
        on=f"on: {{push: {{branches: [{text}]}}}}",
        jobs=f"jobs:\n  test:\n    image: {text}\n    steps:\n      - run: {text}\n",
        extra=f"name: {text}\n",
    ))
    assert w.title == text
    assert list(w.push) == [text]
    assert w.jobs[0].image == text
    assert list(w.jobs[0].steps) == [text]


def test_needs_may_be_one_name():
    w = read(doc(jobs="jobs:\n  a: {image: i, steps: [{run: x}]}\n"
                      "  b: {image: i, needs: a, steps: [{run: x}]}\n"))
    assert {j.name: list(j.needs) for j in w.jobs} == {"a": [], "b": ["a"]}


def test_jobs_come_after_those_they_need():
    w = read(doc(jobs="jobs:\n"
                      "  deploy: {image: i, needs: [test, lint], steps: [{run: x}]}\n"
                      "  test: {image: i, needs: build, steps: [{run: x}]}\n"
                      "  lint: {image: i, steps: [{run: x}]}\n"
                      "  build: {image: i, steps: [{run: x}]}\n"))
    names = [j.name for j in w.jobs]
    assert sorted(names) == ["build", "deploy", "lint", "test"]
    for one in w.jobs:
        for needed in one.needs:
            assert names.index(needed) < names.index(one.name)


@pytest.mark.parametrize("data", [
    pytest.param(doc(extra=f"name: {'n' * 100}\n"), id="name-100"),
    pytest.param(job("image: i\n" + OK_STEPS, name="_" + "a-9" * 16 + "Z"), id="job-name-50"),
    pytest.param(many_jobs(20), id="20-jobs"),
    pytest.param(job("image: i\nsteps:\n" + "  - run: x\n" * 50), id="50-steps"),
    pytest.param(job(f"image: i\nsteps:\n  - run: {'x' * 16384}"), id="run-16KiB"),
    pytest.param(padded(65536), id="file-64KiB"),
])
def test_the_limits_themselves_are_allowed(data):
    assert read(data).jobs


# --- a bad file ------------------------------------------------------------------

J = "image: i\n" + OK_STEPS
CIRCLE = ("jobs:\n  a: {image: i, needs: c, steps: [{run: x}]}\n"
          "  b: {image: i, needs: a, steps: [{run: x}]}\n"
          "  c: {image: i, needs: b, steps: [{run: x}]}\n")


def bad(data, piece, label):
    return pytest.param(data, piece, id=label)


BAD = [
    # unknown keys, at each level
    bad(doc(extra="env: x\n"), "env", "unknown-top"),
    bad(doc(on="on: {push: , release: }"), "release", "unknown-on"),
    bad(doc(on="on: {push: {tags: [a]}}"), "on.push", "unknown-push"),
    bad(doc(on="on: {pull_request: {branches: [a]}}"), "on.pull_request", "unknown-pull"),
    bad(doc(on="on: {workflow_dispatch: {inputs: a}}"), "on.workflow_dispatch", "unknown-manual"),
    bad(doc(on="on: {schedule: [{cron: '0 2 * * *', zone: x}]}"), "zone", "unknown-schedule"),
    bad(job(J + "\nimge: i"), 'jobs.test: unknown key "imge"', "unknown-job"),
    bad(job("image: i\nsteps:\n  - {run: x, shell: sh}"), "shell", "unknown-step"),
    # wrong types, at each level
    bad(b"- a\n- b\n", "", "top-list"),
    bad(b"just text\n", "", "top-text"),
    bad(b"", "", "empty-file"),
    bad(doc(extra="name: [a]\n"), "name", "name-list"),
    bad(doc(on="on: push"), "on", "on-text"),
    bad(doc(on="on: [push]"), "on", "on-list"),
    bad(doc(on="on: {push: yes}"), "on.push", "push-text"),
    bad(doc(on="on: {push: {branches: {a: b}}}"), "on.push.branches", "branches-map"),
    bad(doc(on="on: {push: {branches: [[a]]}}"), "on.push.branches", "branch-list"),
    bad(doc(on="on: {pull_request: yes}"), "on.pull_request", "pull-text"),
    bad(doc(on="on: {workflow_dispatch: yes}"), "on.workflow_dispatch", "manual-text"),
    bad(doc(on="on: {schedule: {cron: '0 2 * * *'}}"), "on.schedule", "schedule-map"),
    bad(doc(on="on: {schedule: ['0 2 * * *']}"), "on.schedule", "schedule-item-text"),
    bad(doc(on="on: {schedule: [{cron: [a]}]}"), "cron", "cron-list"),
    bad(doc(jobs="jobs: [a]\n"), "jobs", "jobs-list"),
    bad(doc(jobs="jobs:\n  test: text\n"), "jobs.test", "job-text"),
    bad(job("image: [i]\n" + OK_STEPS), "jobs.test.image", "image-list"),
    bad(job("needs: {a: b}\n" + J), "jobs.test.needs", "needs-map"),
    bad(job("needs: [[a]]\n" + J), "jobs.test.needs", "need-list"),
    bad(job("image: i\nsteps: {run: x}"), "jobs.test.steps", "steps-map"),
    bad(job("image: i\nsteps: x"), "jobs.test.steps", "steps-text"),
    bad(job("image: i\nsteps:\n  - pytest"), "jobs.test.steps", "step-text"),
    bad(job("image: i\nsteps:\n  - run: [a]"), "jobs.test.steps", "run-list"),
    # missing or empty
    bad(doc(on=""), "on", "no-on"),
    bad(doc(on="on:"), "on", "on-empty"),
    bad(doc(on="on: {}"), "on", "on-empty-map"),
    bad(doc(on="on: {schedule: }"), "schedule", "schedule-empty"),
    bad(doc(on="on: {schedule: [{}]}"), "cron", "no-cron"),
    bad(doc(jobs=""), "jobs", "no-jobs"),
    bad(doc(jobs="jobs:\n"), "jobs", "jobs-empty"),
    bad(doc(jobs="jobs: {}\n"), "jobs", "jobs-empty-map"),
    bad(job(OK_STEPS), "image", "no-image"),
    bad(job("image:\n" + OK_STEPS), "jobs.test.image", "image-empty"),
    bad(job("image: i"), "steps", "no-steps"),
    bad(job("image: i\nsteps: []"), "jobs.test.steps", "steps-empty"),
    bad(job("image: i\nsteps:\n  - {}"), "run", "no-run"),
    bad(job("image: i\nsteps:\n  - run: ''"), "jobs.test.steps", "run-empty"),
    # needs
    bad(job("needs: nobody\n" + J), "nobody", "needs-unknown"),
    bad(doc(jobs="jobs:\n  a: {image: i, steps: [{run: x}]}\n"
                 "  b: {image: i, needs: [a, a], steps: [{run: x}]}\n"), "jobs.b", "needs-twice"),
    bad(job("needs: test\n" + J), "test", "needs-itself"),
    bad(doc(jobs=CIRCLE), "needs", "needs-circle"),
    # names
    bad(job(J, name="1test"), "1test", "job-starts-with-digit"),
    bad(job(J, name="a.b"), "a.b", "job-with-dot"),
    bad(job(J, name="a b"), "a b", "job-with-space"),
    bad(job(J, name='"a / b"'), "a / b", "job-with-slash"),
    bad(job(J, name='"test\\n"'), "jobs", "job-ends-in-newline"),
    bad(job(J, name="t\u00e9st"), "t\u00e9st", "job-not-ascii"),
    bad(doc(extra="name: ''\n"), "name", "name-empty"),
    bad(doc(extra='name: "a\\nb"\n'), "name", "name-two-lines"),
    # too long or too many
    bad(doc(extra=f"name: {'n' * 101}\n"), "name", "name-101"),
    bad(job(J, name="a" * 51), "a" * 51, "job-name-51"),
    bad(many_jobs(21), "jobs", "21-jobs"),
    bad(job("image: i\nsteps:\n" + "  - run: x\n" * 51), "jobs.test.steps", "51-steps"),
    bad(job(f"image: i\nsteps:\n  - run: {'x' * 16385}"), "jobs.test.steps", "run-too-long"),
    bad(padded(65537), "64", "file-too-big"),
    # schedules that cron refuses
    bad(doc(on="on: {schedule: [{cron: '61 * * * *'}]}"), "schedule", "cron-bad"),
    bad(doc(on="on: {schedule: [{cron: '0 0 30 2 *'}]}"), "schedule", "cron-never"),
    # YAML that isn't allowed
    bad(job("image: &a i\nsteps:\n  - run: *a"), "", "alias"),
    bad(job("image: &a i\n" + OK_STEPS), "", "anchor-only"),
    bad(doc(extra="name: a\nname: b\n"), "name", "key-twice-top"),
    bad(job("image: a\n" + J), "image", "key-twice-job"),
    bad(doc() + b"---\nname: two\n", "", "two-documents"),
    bad(doc(extra="name: a\n") + b"# \xff\n", "utf-8", "not-utf8"),
    bad(doc().decode().encode("utf-16"), "utf-8", "utf-16"),
    bad(b"on: [\n", "", "broken-yaml"),
    bad(b"on:\n\tpush:\n", "", "tab-indent"),
    bad(b"[" * 10_000 + b"]" * 10_000, "", "10000-brackets"),
    bad(doc(extra="name: " + "[" * 10_000 + "]" * 10_000 + "\n"), "", "10000-brackets-inside"),
    bad(b"{a: " * 10_000 + b"}" * 10_000, "", "10000-braces"),
]


@pytest.mark.parametrize("data, piece", BAD)
def test_a_bad_file_says_where(data, piece):
    BadWorkflow = wf().BadWorkflow
    with pytest.raises(BadWorkflow) as caught:
        read(data)
    message = str(caught.value)
    assert message
    if piece:  # as a whole word: "on" must not be found inside "one"
        word = r"(?<![a-z0-9_])" + re.escape(piece.lower()) + r"(?![a-z0-9_])"
        assert re.search(word, message.lower()), message


@pytest.mark.parametrize("on, hint", [
    ("on: push", "push:"),
    ("on: [push]", "push:"),
    ("on: {schedule: [{cron: */5 * * * *}]}", "quot"),
    ("on:\n  schedule:\n    - cron: */5 * * * *", "quot"),
    ("on:\n  push:\n    branches: [*]", "quot"),
    ("on:\n  push:\n    branches:\n      - */x", "quot"),
], ids=["on-text", "on-list", "cron-flow", "cron-block", "branches-list", "branch-item"])
def test_a_common_slip_gets_a_hint(on, hint):
    with pytest.raises(wf().BadWorkflow) as caught:
        read(doc(on=on))
    message = str(caught.value)
    assert hint in message.lower(), message


# --- matches ---------------------------------------------------------------------


def push_workflow(*patterns):
    quoted = ", ".join(f"'{p}'" for p in patterns)
    return read(doc(on=f"on: {{push: {{branches: [{quoted}]}}}}"))


@pytest.mark.parametrize("pattern, branch, expected", [
    ("main", "main", True),
    ("main", "main2", False),
    ("main", "xmain", False),
    ("main", "Main", False),
    ("story-*", "story-a", True),
    ("story-*", "story-a/b", False),
    ("story-*", "a-story-a", False),
    ("*", "main", True),
    ("*", "a/b", False),
    ("feature/*", "feature/x", True),
    ("feature/*", "feature/x/y", False),
    ("*/*", "a/b", True),
    ("**", "a/b/c", True),
    ("**", "main", True),
    ("feature/**", "feature/x/y", True),
    ("feature/**", "feature/x", True),
    ("feature/**", "feature", False),
    ("feature/**", "other/x", False),
    ("**-fix", "a/b-fix", True),
    ("**-fix", "a/b-fix/c", False),
    ("v1.0", "v1x0", False),
    ("fix?", "fix1", False),
    ("fix?", "fix?", True),
    ("r[12]", "r1", False),
    ("r[12]", "r[12]", True),
    ("a+", "aa", False),
])
def test_push_pattern(pattern, branch, expected):
    assert bool(wf().matches(push_workflow(pattern), "push", branch)) is expected


def test_any_pattern_is_enough():
    w = push_workflow("main", "story-*")
    assert wf().matches(w, "push", "story-b")
    assert not wf().matches(w, "push", "dev")


def test_push_without_branches_means_every_branch():
    assert wf().matches(read(doc()), "push", "a/b/c")


@pytest.mark.parametrize("on, triggers", [
    ("on: {push: {branches: [main]}}", {"push"}),
    ("on: {pull_request: }", {"pull request"}),
    ("on: {schedule: [{cron: '0 2 * * *'}]}", {"schedule"}),
    ("on: {workflow_dispatch: }", {"manual"}),
], ids=["push", "pull_request", "schedule", "manual"])
def test_matches_only_its_own_triggers(on, triggers):
    w = read(doc(on=on))
    found = {t for t in ("push", "pull request", "schedule", "manual")
             if wf().matches(w, t, "main")}
    assert found == triggers


def test_branches_of_push_do_not_limit_pull_requests():
    w = read(doc(on="on: {push: {branches: [main]}, pull_request: }"))
    assert wf().matches(w, "pull request", "story-a")


# --- files -----------------------------------------------------------------------

FOLDER = ".tinyforge/workflows/"


@pytest.fixture
def commit(tmp_path):
    """commit({path: bytes}) makes a commit in a new repo: (repo, hash)."""
    from tgit import objects
    from tgit.repo import init

    repo = init(tmp_path / "work")

    def make(files):
        stored = {p.encode(): objects.write_object(repo, "blob", d) for p, d in files.items()}
        who = "Ada <ada@example.com> 1700000000 +0000"
        text = (f"tree {objects.write_tree(repo, stored)}\n"
                f"author {who}\ncommitter {who}\n\nm\n")
        return repo, objects.write_object(repo, "commit", text.encode())

    return make


def files(made):
    return wf().files(*made)


def is_bad(value):
    return isinstance(value, wf().BadWorkflow) and bool(str(value))


@pytest.mark.parametrize("tree", [
    {},
    {"a.txt": b"x"},
    {".tinyforge/ci.yml": b"x"},
    {".tinyforge": b"x"},
    {"workflows/ci.yml": b"x"},
], ids=["empty-tree", "other-file", "not-in-workflows", "tinyforge-is-a-file", "wrong-place"])
def test_files_without_the_folder(commit, tree):
    assert files(commit(tree)) == {}


def test_files_are_the_same_bytes_as_git_shows_and_sorted(commit, git, scratch):
    raw = b"name: x\r\n\x00\xff"
    repo, oid = commit({FOLDER + "b.yml": raw, FOLDER + "a.yml": b"", "README": b"r"})
    found = files((repo, oid))
    assert list(found) == ["a.yml", "b.yml"]
    for name, data in found.items():
        shown = git(f"--git-dir={repo}", "cat-file", "blob", f"{oid}:{FOLDER}{name}", cwd=scratch)
        assert data == shown


def test_files_ignores_folders_below_workflows(commit):
    made = commit({FOLDER + "ci.yml": b"a", FOLDER + "old/x.yml": b"b",
                   FOLDER + "lib.yml/y.txt": b"c"})
    assert files(made) == {"ci.yml": b"a"}


@pytest.mark.parametrize("name", [
    "ci.yaml", "README.md", "my ci.yml", "c\u00ed.yml", "CI.YML", ".yml", "a" * 41 + ".yml",
])
def test_files_a_wrong_name_is_an_error_not_overlooked(commit, name):
    found = files(commit({FOLDER + name: b"x", FOLDER + "ok.yml": b"y"}))
    assert set(found) == {name, "ok.yml"}
    assert list(found) == sorted(found)
    assert is_bad(found[name])
    assert found["ok.yml"] == b"y"


def test_files_a_name_of_40_characters_is_allowed(commit):
    name = "A._-9" + "a" * 35 + ".yml"
    assert files(commit({FOLDER + name: b"x"})) == {name: b"x"}


def test_files_20_are_allowed(commit):
    found = files(commit({f"{FOLDER}w{n:02}.yml": b"x" for n in range(20)}))
    assert list(found.values()) == [b"x"] * 20


def test_files_21_are_an_error(commit):
    found = files(commit({f"{FOLDER}w{n:02}.yml": b"x" for n in range(21)}))
    assert any(is_bad(value) for value in found.values())
    assert sum(isinstance(value, bytes) for value in found.values()) <= 20


def test_files_over_64_KiB_is_an_error(commit):
    found = files(commit({FOLDER + "big.yml": b"#" * 65537, FOLDER + "fit.yml": b"#" * 65536}))
    assert is_bad(found["big.yml"])
    assert found["fit.yml"] == b"#" * 65536


def test_files_workflows_being_a_file_runs_nothing(commit):
    found = files(commit({".tinyforge/workflows": b"name: x\n"}))
    assert all(is_bad(value) for value in found.values())
