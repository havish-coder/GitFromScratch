"""M6: `forge.web_read`, reading a bare repo for the web pages. Real Git is the answer key.

Every repo is made with one `git fast-import`, which writes loose objects and ref files, as
our server has them. The module is imported inside `web()`, so each test first builds its
expected value and then fails on its own while web_read is missing.
"""

import importlib
import random
import re
import shutil
import stat
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import run_git

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
START = 1700000000


def web():
    return importlib.import_module("forge.web_read")


def text(value):
    """The contract doesn't say whether names of kinds, statuses and branches are str."""
    return value.decode() if isinstance(value, bytes) else value


# --- building repos ------------------------------------------------------------


def _data(content):
    return b"data %d\n%s\n" % (len(content), content)


def build(folder, commits, branches, head="main"):
    """A bare repo at `folder` -> (folder, {label: hash}).

    commits: [(label, "parent labels", {path: bytes})], each a whole snapshot, dates rising.
    branches: {name: label}.
    """
    folder.mkdir(parents=True, exist_ok=True)
    run_git("init", "-q", "--bare", "--object-format=sha1", "--ref-format=files", cwd=folder)
    stream, marks = [], {}
    for number, (label, parents, files) in enumerate(commits, 1):
        parents = parents.split()
        marks[label] = number
        if not parents:
            stream.append(b"reset refs/work/w\n")
        stream.append(b"commit refs/work/w\nmark :%d\n" % number)
        stream.append(b"committer Ada <ada@example.com> %d +0000\n" % (START + number * 60))
        stream.append(_data(label.encode() + b"\n"))
        if parents:
            stream.append(b"from :%d\n" % marks[parents[0]])
            stream += [b"merge :%d\n" % marks[p] for p in parents[1:]]
        stream.append(b"deleteall\n")
        for path, content in files.items():
            stream.append(b"M 100644 inline %s\n" % path + _data(content))
        stream.append(b"\n")
    for name, label in branches.items():
        stream.append(b"reset refs/heads/%s\nfrom :%d\n\n" % (name.encode(), marks[label]))
    stream.append(b"reset refs/work/w\n\ndone\n")
    exported = folder / "marks.txt"
    if commits:
        run_git(
            "-c", "fastimport.unpackLimit=1000000", "fast-import", "--quiet", "--done",
            f"--export-marks={exported.name}", cwd=folder, input=b"".join(stream),
        )
    by_mark = {}
    if exported.exists():
        for line in exported.read_bytes().decode().split("\n"):
            if line:
                mark, oid = line.split()
                by_mark[int(mark[1:])] = oid
    (folder / "HEAD").write_bytes(f"ref: refs/heads/{head}\n".encode())
    assert not (folder / "packed-refs").exists()
    assert not list((folder / "objects" / "pack").glob("*.pack"))
    return folder, {label: by_mark[mark] for label, mark in marks.items()}


def rev(repo, name):
    return run_git("rev-parse", name, cwd=repo).decode().strip()


def tree_listing(repo, commit):
    """{folder path: [(name, path, is_folder, oid)] as `look` orders it}, from one ls-tree."""
    out = run_git("ls-tree", "-r", "-t", "-z", "--full-tree", commit, cwd=repo)
    folders = {b"": []}
    for record in out.split(b"\0")[:-1]:
        meta, path = record.split(b"\t", 1)
        _, kind, oid = meta.split()
        parent, _, name = path.rpartition(b"/")
        folders[parent].append((name, path, kind == b"tree", oid.decode()))
        if kind == b"tree":
            folders[path] = []
    for entries in folders.values():
        entries.sort(key=lambda e: (not e[2], e[0]))
    return folders


def as_tuple(entry):
    return (entry.name, entry.path, bool(entry.is_folder), entry.oid)


def log_order(repo, *tips):
    return run_git("log", "--topo-order", "--format=%H", *tips, cwd=repo).decode().split()


def all_parents(repo):
    out = run_git("log", "--all", "--format=%H %P", cwd=repo).decode()
    return {words[0]: words[1:] for words in (line.split() for line in out.splitlines())}


# --- the hand-made repo for find, look, read_file -----------------------------

ODD = b"odd \xff\xfe name"
FILES = {
    b"Z": b"upper\n",
    b"x": b"x\n",
    b"x.y": b"xy\n",
    b"z": b"lower\n",
    b"a/one": b"1\n",
    b"a/deep/er/two": b"2\n",
    b"a.b/three": b"3\n",
    b"a-c": b"a-c\n",
    b"with space/and more": b"spaced\n",
    ODD: b"bytes in the name\n",
    ODD + b".d/in": b"inside\n",
    b"text": b"one\ntwo\n",
    b"crlf": b"one\r\ntwo\r\n",
    b"lone_cr": b"one\rtwo\n",
    b"no_end": b"one\ntwo",
    b"empty": b"",
    b"blank": b"\n",
    b"binary": b"a\0b\n",
    b"late_nul": b"a" * 8000 + b"\0\n",
    b"forty": b"0123456789" * 4,
}


@pytest.fixture(scope="module")
def main_repo(tmp_path_factory):
    commits = [
        ("first", "", {b"only": b"1\n"}),
        ("base", "first", FILES),
        ("side", "base", {**FILES, b"side": b"s\n"}),
        ("main", "base", {**FILES, b"main": b"m\n"}),
        ("merge", "main side", {**FILES, b"main": b"m\n", b"side": b"s\n"}),
        ("topic", "base", {**FILES, b"topic": b"t\n"}),
        ("lost", "base", {**FILES, b"lost": b"l\n"}),
    ]
    branches = {"main": "merge", "feature/topic": "topic", "trunk": "base", "doomed": "lost"}
    repo, oids = build(tmp_path_factory.mktemp("main"), commits, branches)
    (repo / "refs" / "heads" / "doomed").unlink()  # "lost" stays stored, on no branch
    # A branch whose name is the hash of another reached commit.
    (repo / "refs" / "heads" / oids["first"]).write_bytes(oids["topic"].encode() + b"\n")
    listing = tree_listing(repo, oids["merge"])
    blobs = {e[1]: e[3] for entries in listing.values() for e in entries if not e[2]}
    return repo, oids, listing, blobs


@pytest.fixture(scope="module")
def empty_repo(tmp_path_factory):
    return build(tmp_path_factory.mktemp("empty"), [], {})[0]


# --- find, reaches -------------------------------------------------------------


@pytest.mark.parametrize("at", [None, ""])
def test_find_without_a_name_takes_heads_branch(main_repo, at):
    repo, oids = main_repo[:2]
    expected = ("main", rev(repo, "HEAD"))
    assert expected[1] == oids["merge"]
    found = web().find(repo, at)
    assert (text(found.branch), found.commit) == expected


def test_find_follows_head_to_another_branch(tmp_path):
    repo, oids = build(tmp_path / "r", [("one", "", {b"f": b"1"})], {"trunk": "one"}, "trunk")
    found = web().find(repo, None)
    assert (text(found.branch), found.commit) == ("trunk", oids["one"])


@pytest.mark.parametrize("name", ["main", "trunk", "feature/topic"])
def test_find_a_branch(main_repo, name):
    repo = main_repo[0]
    expected = rev(repo, f"refs/heads/{name}")
    found = web().find(repo, name)
    assert (text(found.branch), found.commit) == (name, expected)


@pytest.mark.parametrize("label", ["merge", "base", "side", "topic"])
def test_find_a_full_hash_a_branch_reaches(main_repo, label):
    repo, oids = main_repo[:2]
    found = web().find(repo, oids[label])
    assert (found.branch, found.commit) == (None, oids[label])


def test_find_a_branch_wins_over_a_hash(main_repo):
    repo, oids = main_repo[:2]
    found = web().find(repo, oids["first"])
    assert (text(found.branch), found.commit) == (oids["first"], oids["topic"])


def test_find_hides_a_stored_commit_no_branch_reaches(main_repo):
    repo, oids = main_repo[:2]
    assert run_git("cat-file", "-t", oids["lost"], cwd=repo) == b"commit\n"
    wr = web()
    with pytest.raises(wr.Missing):
        wr.find(repo, oids["lost"])


JUNK = ["nope", "MAIN", "feature", "feature/", "../HEAD", "refs/heads/main", "HEAD",
        "main~1", "0" * 40, "g" * 40]


@pytest.mark.parametrize("at", JUNK)
def test_find_junk_is_missing(main_repo, at):
    repo = main_repo[0]
    wr = web()
    with pytest.raises(wr.Missing):
        wr.find(repo, at)


@pytest.mark.parametrize("length", [4, 7, 39])
def test_find_a_short_hash_is_missing(main_repo, length):
    repo, oids = main_repo[:2]
    wr = web()
    with pytest.raises(wr.Missing):
        wr.find(repo, oids["merge"][:length])


def test_find_a_tree_or_blob_hash_is_missing(main_repo):
    repo, oids, _, blobs = main_repo
    tree = rev(repo, oids["merge"] + "^{tree}")
    wr = web()
    for oid in (tree, blobs[b"text"]):
        with pytest.raises(wr.Missing):
            wr.find(repo, oid)


@pytest.mark.parametrize("at", [None, "", "main", "0" * 40])
def test_find_in_an_empty_repo_is_missing(empty_repo, at):
    wr = web()
    with pytest.raises(wr.Missing):
        wr.find(empty_repo, at)


@pytest.mark.parametrize("at", [None, ""])
def test_find_takes_the_first_branch_by_name_if_heads_branch_does_not_exist(tmp_path, at):
    commits = [("one", "", {b"f": b"1"}), ("two", "one", {b"f": b"2"})]
    repo, oids = build(tmp_path / "r", commits, {"trunk": "two", "a/first": "one", "b": "two"})
    found = web().find(repo, at)
    assert (text(found.branch), found.commit) == ("a/first", oids["one"])


def test_reaches_only_what_a_branch_reaches(main_repo, empty_repo):
    repo, oids = main_repo[:2]
    wr = web()
    for label in ("merge", "side", "first", "topic"):
        assert wr.reaches(repo, oids[label]) is True, label
    assert wr.reaches(repo, oids["lost"]) is False
    assert wr.reaches(repo, "0" * 40) is False
    assert wr.reaches(empty_repo, oids["merge"]) is False


# --- look ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", [b"", b"a", b"a/deep", b"a/deep/er", b"a.b", b"with space", ODD + b".d"]
)
def test_look_a_folder_matches_git_ls_tree(main_repo, path):
    repo, oids, listing, _ = main_repo
    wr = web()
    assert [as_tuple(e) for e in wr.look(repo, oids["merge"], path)] == listing[path]


def test_look_puts_folders_first_each_in_byte_order(main_repo):
    repo, oids = main_repo[:2]
    wr = web()
    entries = wr.look(repo, oids["merge"], b"")
    folders = [e.name for e in entries if e.is_folder]
    files = [e.name for e in entries if not e.is_folder]
    assert [e.name for e in entries] == folders + files
    assert folders == [b"a", b"a.b", ODD + b".d", b"with space"]  # Git stores a.b before a
    assert files == sorted(files)


@pytest.mark.parametrize(
    "path", [b"text", b"x.y", b"a/deep/er/two", b"with space/and more", ODD, ODD + b".d/in"]
)
def test_look_a_file_gives_its_one_entry(main_repo, path):
    repo, oids, listing, _ = main_repo
    parent = path.rpartition(b"/")[0]
    (expected,) = [e for e in listing[parent] if e[1] == path]
    wr = web()
    entry = wr.look(repo, oids["merge"], path)
    assert isinstance(entry, wr.Entry)
    assert as_tuple(entry) == expected


BAD = [b"..", b".", b"/", b"/a", b"a/", b"a//one", b"a/../a", b"a/./one", b"./a", b"a/..",
       b"nope", b"a/nope", b"A", b"text/", b"text/x", b"a/one/x", b"a\\one", b"a/deep/er/two/x"]


@pytest.mark.parametrize("path", BAD)
def test_look_a_bad_or_absent_path_is_missing(main_repo, path):
    repo, oids = main_repo[:2]
    wr = web()
    with pytest.raises(wr.Missing):
        wr.look(repo, oids["merge"], path)


def test_look_at_the_empty_tree_lists_nothing(tmp_path):
    repo, oids = build(tmp_path / "r", [("none", "", {})], {"main": "none"})
    assert rev(repo, "main^{tree}") == EMPTY_TREE
    assert web().look(repo, oids["none"], b"") == []


def test_look_reads_only_the_trees_on_the_way(main_repo, tmp_path):
    repo, oids, listing, _ = main_repo
    copy = tmp_path / "copy"
    shutil.copytree(repo, copy)
    elsewhere = rev(copy, oids["merge"] + ":a.b")
    loose = copy / "objects" / elsewhere[:2] / elsewhere[2:]
    loose.chmod(stat.S_IWRITE)
    loose.unlink()
    wr = web()
    assert [as_tuple(e) for e in wr.look(copy, oids["merge"], b"a")] == listing[b"a"]


# --- read_file -----------------------------------------------------------------

LINES = {
    b"text": [b"one", b"two"],
    b"crlf": [b"one", b"two"],
    b"lone_cr": [b"one\rtwo"],
    b"no_end": [b"one", b"two"],
    b"empty": [],
    b"blank": [b""],
    b"binary": None,
    b"late_nul": [b"a" * 8000 + b"\0"],
}


@pytest.mark.parametrize("path", LINES, ids=bytes.decode)
def test_read_file(main_repo, path):
    repo, _, _, blobs = main_repo
    size = int(run_git("cat-file", "-s", blobs[path], cwd=repo))
    assert size == len(FILES[path])
    result = web().read_file(repo, blobs[path])
    lines = None if result.lines is None else list(result.lines)
    assert (result.size, lines) == (size, LINES[path])


@pytest.mark.parametrize("limit, shown", [(41, True), (40, True), (39, False)])
def test_read_file_shows_up_to_max_file(main_repo, monkeypatch, limit, shown):
    repo, _, _, blobs = main_repo
    wr = web()
    monkeypatch.setattr(wr, "MAX_FILE", limit)
    result = wr.read_file(repo, blobs[b"forty"])
    assert result.size == 40
    assert result.lines == ([FILES[b"forty"]] if shown else None)


# --- last_changes --------------------------------------------------------------


def _story(**branches):
    """Hand-made histories that share one repo, each on its own branch and root."""
    commits, heads = [], {}
    for name, steps in branches.items():
        for label, parents, files in steps:
            parents = " ".join(f"{name}.{p}" for p in parents.split())
            commits.append((f"{name}.{label}", parents, files))
        heads[name] = f"{name}.{steps[-1][0]}"
    return commits, heads


F = {b"f": b"0\n", b"g": b"0\n", b"d/x": b"0\n", b"d/e/y": b"0\n"}
STORIES = dict(
    line=[
        ("a", "", F),
        ("b", "a", {**F, b"f": b"1\n"}),
        ("c", "b", {**F, b"f": b"1\n", b"d/x": b"1\n"}),
        ("d", "c", {**F, b"f": b"1\n", b"d/x": b"1\n", b"d/e/y": b"1\n"}),
        ("e", "d", {**F, b"f": b"1\n", b"d/x": b"1\n", b"d/e/y": b"1\n", b"new": b""}),
    ],
    back=[
        ("a", "", F),
        ("b", "a", {**F, b"f": b"1\n", b"d/x": b"1\n"}),
        ("c", "b", F),
        ("d", "c", {**F, b"g": b"1\n"}),
    ],
    one_side=[
        ("a", "", F),
        ("main", "a", {**F, b"g": b"1\n"}),
        ("side", "a", {**F, b"f": b"1\n", b"d/x": b"1\n"}),
        ("m", "main side", {**F, b"g": b"1\n", b"f": b"1\n", b"d/x": b"1\n"}),
    ],
    both_same=[
        ("a", "", F),
        ("main", "a", {**F, b"f": b"1\n", b"d/e/y": b"1\n"}),
        ("side", "a", {**F, b"f": b"1\n", b"d/e/y": b"1\n", b"g": b"1\n"}),
        ("m", "main side", {**F, b"f": b"1\n", b"d/e/y": b"1\n", b"g": b"1\n"}),
    ],
    solved=[
        ("a", "", F),
        ("main", "a", {**F, b"f": b"1\n", b"d/x": b"1\n"}),
        ("side", "a", {**F, b"f": b"2\n", b"d/x": b"2\n"}),
        ("m", "main side", {**F, b"f": b"3\n", b"d/x": b"3\n"}),
        ("n", "m", {**F, b"f": b"3\n", b"d/x": b"3\n", b"g": b"1\n"}),
    ],
    again=[
        ("a", "", F),
        ("gone", "a", {b"g": b"0\n"}),
        ("back", "gone", F),
        ("later", "back", {**F, b"g": b"1\n"}),
    ],
)


def random_history(rng, prefix):
    """Snapshots over a few paths, with branches, merges and now and then an octopus."""
    paths = [b"f", b"g", b"h", b"d/x", b"d/y", b"d/e/z"]
    value = lambda: rng.choice([b"0\n", b"1\n", b"2\n"])
    commits = [(f"{prefix}0", "", {p: value() for p in rng.sample(paths, 4)})]
    files, heads = {f"{prefix}0": commits[0][2]}, [f"{prefix}0"]
    for number in range(1, rng.randint(8, 13)):
        label, roll = f"{prefix}{number}", rng.random()
        if roll < 0.3 and len(heads) > 1:
            count = 3 if len(heads) > 2 and rng.random() < 0.4 else 2
            parents = rng.sample(heads, count)
            snapshot = {}
            for path in paths:  # each path from any parent, or a new answer to a "conflict"
                chosen = files[rng.choice(parents)].get(path)
                if rng.random() < 0.1:
                    chosen = b"3\n"
                if chosen is not None:
                    snapshot[path] = chosen
        else:
            parents = [rng.choice(heads)]
            snapshot = dict(files[parents[0]])
            for path in rng.sample(paths, rng.randint(1, 3)):
                if path in snapshot and rng.random() < 0.2:
                    del snapshot[path]
                else:
                    snapshot[path] = value()
        commits.append((label, " ".join(parents), snapshot))
        files[label] = snapshot
        if roll < 0.5 and len(parents) == 1 and len(heads) < 4:
            heads.append(label)  # a new line; the parent stays a head
        else:
            heads = [h for h in heads if h not in parents] + [label]
    return commits, heads


def ask_git(repo, questions):
    """{(commit, path): `git log -1 --format=%H commit -- path`}, several at a time."""

    def one(question):
        commit, path = question
        out = run_git("log", "-1", "--format=%H", commit, "--", path.decode(), cwd=repo,
                      env={"GIT_LITERAL_PATHSPECS": "1"})
        return out.decode().strip()

    with ThreadPoolExecutor(16) as pool:  # a git process is slow to start here
        return dict(zip(questions, pool.map(one, questions)))


def folder_answers(repo, commits):
    """[(commit, folder, {path: hash})] for every folder of every commit, by Git."""
    with ThreadPoolExecutor(16) as pool:
        listings = dict(zip(commits, pool.map(lambda oid: tree_listing(repo, oid), commits)))
    questions = [
        (oid, entry[1]) for oid in commits for entries in listings[oid].values()
        for entry in entries
    ]
    answers = ask_git(repo, questions)
    return [
        (oid, folder, {e[1]: answers[oid, e[1]] for e in entries})
        for oid, listing in listings.items()
        for folder, entries in listing.items()
    ]


@pytest.fixture(scope="module")
def stories(tmp_path_factory):
    commits, heads = _story(**STORIES)
    repo, oids = build(tmp_path_factory.mktemp("stories"), commits, heads)
    tips = {name: oids[f"{name}.{steps[-1][0]}"] for name, steps in STORIES.items()}
    answers = folder_answers(repo, list(tips.values()))  # one pool for all of them
    wanted = {name: [a for a in answers if a[0] == tip] for name, tip in tips.items()}
    return repo, oids, wanted


def check_last_changes(wr, repo, answers):
    for commit, folder, expected in answers:
        entries = wr.look(repo, commit, folder)
        assert wr.last_changes(repo, commit, entries) == expected, (commit, folder)


@pytest.mark.parametrize("story", STORIES)
def test_last_changes_matches_git_log(stories, story):
    repo, _, wanted = stories
    check_last_changes(web(), repo, wanted[story])


def test_last_changes_of_one_file(stories):
    repo, oids, _ = stories
    tip = oids["solved.n"]
    expected = ask_git(repo, [(tip, b"d/x")])
    assert expected[tip, b"d/x"] == oids["solved.m"]
    wr = web()
    entry = wr.look(repo, tip, b"d/x")
    assert wr.last_changes(repo, tip, [entry]) == {b"d/x": oids["solved.m"]}


@pytest.mark.parametrize("back, settled", [
    (3, {b"new": "e", b"d": "d"}),  # f is settled 4th from the tip, g 5th
    (1, {b"new": "e"}),
])
def test_last_changes_leaves_out_what_look_back_does_not_settle(
    stories, monkeypatch, back, settled
):
    repo, oids, wanted = stories
    ((tip, _, answers),) = [a for a in wanted["line"] if a[1] == b""]
    assert answers == {b"new": oids["line.e"], b"d": oids["line.d"],
                       b"f": oids["line.b"], b"g": oids["line.a"]}
    wr = web()
    entries = wr.look(repo, tip, b"")
    monkeypatch.setattr(wr, "LOOK_BACK", back)
    result = wr.last_changes(repo, tip, entries)
    assert all(result[path] == answers[path] for path in result)  # nothing wrong
    assert b"g" not in result and b"f" not in result
    if back == 3:
        assert result == {path: oids[f"line.{label}"] for path, label in settled.items()}
    else:  # whether the tip itself is settled with LOOK_BACK=1 is for the count to say
        assert set(result) <= set(settled)


@pytest.fixture(scope="module")
def randoms(tmp_path_factory):
    """20 histories in one repo, their roots unrelated."""
    commits, branches, tips = [], {}, []
    for number in range(20):
        more, heads = random_history(random.Random(600 + number), f"r{number}c")
        commits += more
        branches.update({f"r{number}-{i}": head for i, head in enumerate(heads)})
        tips.append(more[-1][0])
    repo, oids = build(tmp_path_factory.mktemp("random"), commits, branches)
    merges = sum(len(parents.split()) > 1 for _, parents, _ in commits)
    octopus = sum(len(parents.split()) > 2 for _, parents, _ in commits)
    assert merges > 20 and octopus > 0
    return repo, oids, [oids[t] for t in tips], {n: oids[l] for n, l in branches.items()}


@pytest.fixture(scope="module")
def random_answers(randoms):
    repo, _, tips, _ = randoms
    return folder_answers(repo, tips)


def test_last_changes_matches_git_log_on_random_histories(randoms, random_answers):
    check_last_changes(web(), randoms[0], random_answers)


@pytest.fixture(scope="module")
def wide(tmp_path_factory):
    """600 files and 120 commits in a row; each commit changes only the file `busy`."""
    still = {b"file%04d" % n: b"same\n" for n in range(600)}
    commits = [
        (f"c{n}", f"c{n - 1}" if n else "", {**still, b"busy": b"%d\n" % n}) for n in range(120)
    ]
    return build(tmp_path_factory.mktemp("wide"), commits, {"main": "c119"})


def test_last_changes_needs_no_more_memory_for_a_longer_history(wide):
    repo, oids = wide
    wr = web()

    def peak(label):
        entries = wr.look(repo, oids[label], b"")
        tracemalloc.start()
        try:
            result = wr.last_changes(repo, oids[label], entries)
            used = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert result == {e.path: oids[label if e.name == b"busy" else "c0"] for e in entries}
        return used

    assert peak("c119") < 1.3 * peak("c49")


def count_entries(wr, monkeypatch):
    """A list that gets the number of entries of every tree web_read reads from now on."""
    sizes, real = [], wr._tree

    def counting(repo, oid):
        found = real(repo, oid)
        sizes.append(len(found))
        return found

    monkeypatch.setattr(wr, "_tree", counting)
    return sizes


def test_last_changes_stops_after_max_read_and_does_not_guess(wide, monkeypatch):
    repo, oids = wide
    wr = web()
    entries = wr.look(repo, oids["c119"], b"")
    monkeypatch.setattr(wr, "MAX_READ", 10 * 601, raising=False)
    sizes = count_entries(wr, monkeypatch)
    assert wr.last_changes(repo, oids["c119"], entries) == {b"busy": oids["c119"]}
    assert 9 * 601 <= sum(sizes) <= 11 * 601


def test_last_changes_stops_between_the_parents_of_one_commit(tmp_path, monkeypatch):
    # f is as in the last parent. Stopping before that one must not blame the merge for f.
    sides = [(f"s{n}", "", {b"f": b"%d\n" % n}) for n in range(8)]
    merge = ("m", " ".join(label for label, _, _ in sides), {b"f": b"7\n"})
    repo, oids = build(tmp_path / "r", [*sides, merge], {"main": "m"})
    wr = web()
    entries = wr.look(repo, oids["m"], b"")
    assert wr.last_changes(repo, oids["m"], entries) == {b"f": oids["s7"]}
    monkeypatch.setattr(wr, "MAX_READ", 4, raising=False)
    sizes = count_entries(wr, monkeypatch)
    assert wr.last_changes(repo, oids["m"], entries) == {}
    assert sum(sizes) <= 5


# --- history -------------------------------------------------------------------


def all_rows(wr, repo, tips):
    rows, more = wr.history(repo, tips, 0, 10_000)
    assert more is False
    return rows


def check_lanes(rows, parents):
    """The rules that hold for every whole history, read off the rows alone."""
    above = set()  # the lanes that come down into the next row
    for index, row in enumerate(rows):
        for lanes in (row.into, row.out, row.past):
            assert list(lanes) == sorted(set(lanes)), row
        into, out, past = set(row.into), set(row.out), set(row.past)
        assert not into & past, row
        assert into | past == above, f"row {index}: the row above gives {sorted(above)}"
        if into:
            assert row.column == min(into), row
        else:  # a commit nothing waits for takes the first free lane
            assert row.column == next(n for n in range(len(past) + 1) if n not in past), row
        assert len(out) == len(parents[row.oid]), row
        reached = set()
        for lane in out:
            for below in rows[index + 1 :]:
                if lane in below.into:
                    reached.add(below.oid)
                    break
                assert lane in below.past, f"lane {lane} of {row.oid} breaks off"
            else:
                raise AssertionError(f"lane {lane} of {row.oid} never ends")
        assert reached == set(parents[row.oid]), row
        above = out | past
    assert not above


def test_history_of_a_branch_and_a_merge_has_these_columns(tmp_path):
    commits = [("A", "", {}), ("B", "A", {}), ("C", "A", {}), ("D", "B", {}),
               ("M", "D C", {})]
    repo, oids = build(tmp_path / "r", commits, {"main": "M"})
    assert log_order(repo, "main") == [oids[x] for x in "MCDBA"]
    expected = [
        # commit, column, into, out, past
        ("M", 0, [], [0, 1], []),
        ("C", 1, [1], [1], [0]),
        ("D", 0, [0], [0], [1]),
        ("B", 0, [0], [1], [1]),  # its parent A is waited for in lane 1
        ("A", 1, [1], [], []),
    ]
    rows = all_rows(web(), repo, [oids["M"]])
    assert [(r.oid, r.column, list(r.into), list(r.out), list(r.past)) for r in rows] == [
        (oids[label], *rest) for label, *rest in expected
    ]


def test_history_order_of_one_tip_matches_git(randoms):
    repo, _, tips, _ = randoms
    wanted = [(tip, log_order(repo, tip)) for tip in tips[:4]]
    wr = web()
    for tip, order in wanted:
        assert [row.oid for row in all_rows(wr, repo, [tip])] == order


def test_history_order_of_several_tips_matches_git(randoms):
    repo, _, _, branches = randoms
    everything = list(branches.values())
    some = random.Random(1).sample(everything, 12)
    twice = [everything[0], everything[0], rev(repo, everything[0] + "~1")]
    wanted = [(tips, log_order(repo, *tips)) for tips in (everything, some, twice)]
    wr = web()
    for tips, order in wanted:
        assert [row.oid for row in all_rows(wr, repo, tips)] == order


def test_history_rows_carry_the_commit(main_repo):
    repo, oids = main_repo[:2]
    parents = all_parents(repo)
    wr = web()
    for row in all_rows(wr, repo, [oids["merge"]]):
        assert list(row.commit.parents) == parents[row.oid]


def test_history_lanes_connect_every_commit_with_its_parents(randoms):
    repo, _, tips, branches = randoms
    parents = all_parents(repo)
    wr = web()
    for tip in tips:
        check_lanes(all_rows(wr, repo, [tip]), parents)
    check_lanes(all_rows(wr, repo, list(branches.values())), parents)


def plain(rows):
    return [(r.oid, r.column, list(r.into), list(r.out), list(r.past)) for r in rows]


def test_history_pages_join_into_the_whole(randoms):
    repo, _, _, branches = randoms
    tips = list(branches.values())[:6]
    total = len(log_order(repo, *tips))
    wr = web()
    whole = plain(all_rows(wr, repo, tips))
    assert len(whole) == total
    for count in (1, 3, 7, total - 1, total, total + 1):
        joined = []
        for skip in range(0, total, count):
            rows, more = wr.history(repo, tips, skip, count)
            assert more is (skip + count < total), (skip, count)
            assert len(rows) == min(count, total - skip)
            joined += plain(rows)
        assert joined == whole, count
    for skip in (total, total + 5):
        assert wr.history(repo, tips, skip, 3) == ([], False)


# --- changes -------------------------------------------------------------------

TEN = b"".join(b"line %d\n" % n for n in range(1, 41))
OLD = {
    b"def.py": b"def one():\n    a\n    b\n    c\n    d\n    return 1\n",
    b"long": TEN,
    b"gone": b"bye\nbye\n",
    b"gone_empty": b"",
    b"bin": b"\0\1\2",
    b"to_bin": b"text\n",
    b"add_end": b"a\nb",
    b"drop_end": b"a\nb\n",
    b"keep_no_end": b"a\nb\nc",
    b"emptied": b"a\nb\n",
    b"filled": b"",
    b"same": b"same\n",
    b"x": b"a file\n",
    b"a/inner": b"1\n",
    b"a.txt": b"1\n",
    ODD: b"1\n",
}
NEW = {
    b"def.py": b"def one():\n    a\n    b\n    c\n    d\n    return 2\n",
    b"long": TEN.replace(b"line 2\n", b"two\n").replace(b"line 30\n", b"line 30\nmore\n"),
    b"bin": b"\0\1\3",
    b"to_bin": b"te\0xt\n",
    b"add_end": b"a\nb\n",
    b"drop_end": b"a\nb",
    b"keep_no_end": b"A\nb\nc",
    b"emptied": b"",
    b"filled": b"now\n",
    b"same": b"same\n",
    b"x/y": b"a folder now\n",
    b"a/inner": b"2\n",
    b"a.txt": b"2\n",
    ODD: b"2\n",
    b"with space": b"new\n",
    b"new_empty": b"",
    b"new_bin": b"\0",
    b"new_no_end": b"end",
}


def git_diff(repo, old, new):
    """{path: (status, added, removed, rows)} from one `git diff`, in Git's order.

    A row is (kind, old line, new line, text); a binary file has None for its counts.
    """
    out = run_git("diff", "--no-indent-heuristic", "--no-renames", "--no-color",
                  "--no-ext-diff", "--raw", "--numstat", "-p", "-z", old or EMPTY_TREE, new,
                  cwd=repo)
    if not out:
        return {}
    head, _, patch = out.partition(b"\0\0")
    records = head.split(b"\0")
    statuses, counts = {}, {}
    index = 0
    while index < len(records):
        if records[index].startswith(b":"):
            letter = records[index].split()[-1]
            statuses[records[index + 1]] = {b"A": "added", b"D": "deleted", b"M": "changed"}[letter]
            index += 2
        else:
            added, removed, path = records[index].split(b"\t", 2)
            counts[path] = (None, None) if added == b"-" else (int(added), int(removed))
            index += 1
    blocks, inside = [], False
    for line in patch.split(b"\n"):
        if line.startswith(b"diff --git "):
            blocks.append([])
            inside = False
            continue
        header = re.match(rb"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)", line)
        if header:
            old_at, new_at = int(header[1]), int(header[2])
            blocks[-1].append(("@", old_at, new_at, header[3].removeprefix(b" ")))
            inside = True
        elif inside and line:
            mark = line[:1].decode()
            if mark == "\\":
                blocks[-1].append(("\\", None, None, None))
                continue
            blocks[-1].append((mark, old_at if mark != "+" else None,
                               new_at if mark != "-" else None, line[1:].rstrip(b"\r")))
            old_at += mark != "+"
            new_at += mark != "-"
    assert len(blocks) == len(statuses) == len(counts)
    return {path: (statuses[path], *counts[path], block) for path, block in zip(counts, blocks)}


def diff_row(row):
    """A DiffRow without what the contract leaves open: the text of a "\\" row, the space
    before a hunk's heading, and a "\\r" at a line's end."""
    kind = text(row.kind)
    if kind == "\\":
        return (kind, row.old, row.new, None)
    body = row.text.removeprefix(b" ") if kind == "@" else row.text.rstrip(b"\r")
    return (kind, row.old, row.new, body)


def check_changes(wr, repo, old, new, expected):
    result = wr.changes(repo, old, new)
    assert [f.path for f in result] == list(expected)
    for file in result:
        status, added, removed, rows = expected[file.path]
        note = None if added is not None else "binary"
        assert (text(file.status), file.added, file.removed, text(file.note)) == (
            status, added, removed, note), file.path
        assert [diff_row(r) for r in file.rows] == rows, file.path


@pytest.fixture(scope="module")
def diffs(tmp_path_factory):
    crlf = {b"win": b"one\r\ntwo\r\n"}
    commits = [("old", "", OLD), ("new", "old", NEW), ("win", "", crlf),
               ("win2", "win", {b"win": b"one\r\n2\r\n"})]
    repo, oids = build(tmp_path_factory.mktemp("diffs"), commits, {"main": "new", "w": "win2"})
    return repo, oids


def test_changes_between_two_commits_match_git_diff(diffs):
    repo, oids = diffs
    expected = git_diff(repo, oids["old"], oids["new"])
    assert list(expected) == sorted(expected) and len(expected) == 20
    kinds = {row[0] for entry in expected.values() for row in entry[3]}
    assert kinds == {"@", " ", "+", "-", "\\"}
    assert expected[b"def.py"][3][0] == ("@", 3, 3, b"def one():")
    check_changes(web(), repo, oids["old"], oids["new"], expected)


def test_changes_the_other_way_round_match_git_diff(diffs):
    repo, oids = diffs
    expected = git_diff(repo, oids["new"], oids["old"])
    check_changes(web(), repo, oids["new"], oids["old"], expected)


@pytest.mark.parametrize("label", ["old", "new"])
def test_changes_of_a_first_commit_add_every_file(diffs, label):
    repo, oids = diffs
    expected = git_diff(repo, None, oids[label])
    assert {entry[0] for entry in expected.values()} == {"added"}
    check_changes(web(), repo, None, oids[label], expected)


def test_changes_with_crlf_lines(diffs):
    repo, oids = diffs
    expected = git_diff(repo, oids["win"], oids["win2"])
    check_changes(web(), repo, oids["win"], oids["win2"], expected)


def test_changes_of_a_commit_with_itself_are_none(diffs):
    repo, oids = diffs
    assert git_diff(repo, oids["new"], oids["new"]) == {}
    assert list(web().changes(repo, oids["new"], oids["new"])) == []


# --- the limits of a diff ------------------------------------------------------


def ten_lines(letter):
    return b"".join(b"%s %04d\n" % (letter, n) for n in range(10))  # 70 bytes


@pytest.fixture(scope="module")
def limits(tmp_path_factory):
    three = {name: ten_lines(name) for name in (b"a", b"b", b"c")}
    small = {name: b"small\n" for name in three}
    commits = [("three", "", three), ("small", "three", small)]
    return build(tmp_path_factory.mktemp("limits"), commits, {"main": "small"})


def summary(files):
    return [(f.path, text(f.note), f.added, f.removed, len(f.rows)) for f in files]


def too_large(path):
    return (path, "too large", None, None, 0)


def test_changes_shows_a_file_of_exactly_max_file(limits, monkeypatch):
    repo, oids = limits
    wr = web()
    monkeypatch.setattr(wr, "MAX_FILE", 70)
    assert summary(wr.changes(repo, None, oids["three"])) == [
        (name, None, 10, 0, 11) for name in (b"a", b"b", b"c")
    ]


@pytest.mark.parametrize("pair", [(None, "three"), ("three", "small"), ("small", "three")])
def test_changes_notes_a_side_over_max_file(limits, monkeypatch, pair):
    repo, oids = limits
    old, new = (oids.get(label) for label in pair)
    wr = web()
    monkeypatch.setattr(wr, "MAX_FILE", 69)
    assert summary(wr.changes(repo, old, new)) == [too_large(p) for p in (b"a", b"b", b"c")]


@pytest.mark.parametrize("limit, value", [("MAX_ROWS", 0), ("MAX_DIFF", 0)])
def test_changes_with_nothing_left_shows_no_rows(limits, monkeypatch, limit, value):
    repo, oids = limits
    wr = web()
    monkeypatch.setattr(wr, limit, value)
    result = wr.changes(repo, None, oids["three"])
    assert summary(result) == [too_large(p) for p in (b"a", b"b", b"c")]
    assert [text(f.status) for f in result] == ["added"] * 3


@pytest.mark.parametrize("limit, value", [("MAX_ROWS", 15), ("MAX_DIFF", 100)])
def test_changes_stops_showing_files_when_a_limit_is_used_up(
    limits, monkeypatch, limit, value
):
    repo, oids = limits
    wr = web()
    monkeypatch.setattr(wr, limit, value)
    first, _, last = summary(wr.changes(repo, None, oids["three"]))
    assert first == (b"a", None, 10, 0, 11)
    assert last == too_large(b"c")


def test_changes_lists_files_after_max_listed_without_opening_them(tmp_path, monkeypatch):
    files = {name: ten_lines(name) for name in (b"a", b"b", b"c", b"d")}
    repo, oids = build(tmp_path / "r", [("one", "", files)], {"main": "one"})
    for name in ("c", "d"):  # opening one of these would be a fault
        oid = rev(repo, f"{oids['one']}:{name}")
        loose = repo / "objects" / oid[:2] / oid[2:]
        loose.chmod(stat.S_IWRITE)
        loose.unlink()
    wr = web()
    monkeypatch.setattr(wr, "MAX_LISTED", 2, raising=False)
    result = wr.changes(repo, None, oids["one"])
    shown = [(name, None, 10, 0, 11) for name in (b"a", b"b")]
    assert summary(result) == [*shown, too_large(b"c"), too_large(b"d")]
    assert [text(f.status) for f in result] == ["added"] * 4


def test_the_limits_are_those_of_the_contract():
    wr = web()
    assert (wr.MAX_READ, wr.MAX_LISTED) == (1_000_000, 1000)
