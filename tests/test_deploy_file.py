"""The file .tinyforge/deploy.yml (docs/contracts/m8.md, section 3)."""

import json

import pytest

FULL = b"""\
image: tinyforge/job
start: python -m prices.serve
port: 8000
smoke: /health
settings:
  prod:
    GREETING: "Hello"
    LIMIT: 010
"""
WHOLE = {
    "image": "tinyforge/job", "start": "python -m prices.serve", "port": 8000,
    "smoke": "/health", "settings": {"prod": {"GREETING": "Hello", "LIMIT": "010"}},
}


def module():
    from forge import deploy_file

    return deploy_file


def read(data):
    return module().read(data)


def doc(**parts):
    """A small valid file with these parts replaced, or left out if None."""
    lines = {"image": "i", "start": "run", "port": "8000", "smoke": "/"} | parts
    return "".join(f"{key}: {text}\n" for key, text in lines.items() if text is not None).encode()


def refused(data):
    with pytest.raises(module().BadDeployFile) as error:
        read(data)
    said = str(error.value)
    assert said and said.splitlines() == [said]
    return said


def test_a_full_file_and_the_smallest():
    assert read(FULL) == WHOLE
    assert read(doc()) == {
        "image": "i", "start": "run", "port": 8000, "smoke": "/", "settings": {}}


def test_what_is_read_can_be_saved_as_json():
    assert json.loads(json.dumps(read(FULL))) == WHOLE


@pytest.mark.parametrize("key", ["image", "start", "port", "smoke"])
def test_a_missing_or_empty_part(key):
    assert key in refused(doc(**{key: None}))
    assert key in refused(doc(**{key: ""}))
    assert key in refused(doc(**{key: "[a]"}))


def test_only_known_keys():
    assert '"dockerfile"' in refused(doc(dockerfile="x"))
    assert '"test"' in refused(doc(settings="{test: {A: b}}"))
    assert '"build"' in refused(doc(settings="{build: {A: b}}"))


@pytest.mark.parametrize("data", [
    b"", b"- a\n", b"a: [", b"\xff", doc(image="&x i"), doc(image="*x"), doc() + b"port: 9000\n",
    doc() + b"---\n" + doc(), doc() + b"#" * 65536, doc(start='"a\\0b"'),
], ids=["empty", "list", "broken", "not-utf8", "anchor", "alias", "twice", "two", "large", "nul"])
def test_what_the_strict_reader_refuses(data):
    refused(data)


@pytest.mark.parametrize("image", [
    "tinyforge/job", "python:3.13-slim", "ghcr.io/a_b/c:1", "localhost:5000/x", "a" * 200])
def test_good_images(image):
    assert read(doc(image=image))["image"] == image


@pytest.mark.parametrize("image", [
    '"a b"', '"a\\nRUN x"', '"--platform=x"', '"$X"', '"a\\\\"', '"é"', "a" * 201, '"a\\n"'])
def test_bad_images(image):
    assert refused(doc(image=image)).startswith("image: ")


def test_start_is_one_line_of_at_most_1000_characters():
    assert read(doc(start="é" * 1000))["start"] == "é" * 1000
    assert read(doc(start="'python -c \"print(1)\" | cat'"))["start"] == 'python -c "print(1)" | cat'
    for bad in ["x" * 1001, '"a\\nb"', '"a\\n"', '"a\\rb"', '"a\\u2028b"', '"\\e[1m"', '"  "']:
        assert refused(doc(start=bad)).startswith("start: ")


def test_ports():
    for good in (1024, 8000, 65535):
        assert read(doc(port=good))["port"] == good
    for bad in (0, 80, 1023, 65536, 99999, -8000, "8000.0", "0x1F90", "08000", "٨٠٠٠", "8e3",
                "9" * 5000):
        assert refused(doc(port=bad)).startswith("port: ")


def test_smoke_is_a_path():
    for good in ("/", "/health", "/a/b?c=d&e=%20", "/" + "a" * 199):
        assert read(doc(smoke=f"'{good}'"))["smoke"] == good
    for bad in ("health", "http://example.org/", "/a b", "/é", "/" + "a" * 200, "\\n"):
        assert refused(doc(smoke=f'"{bad}"')).startswith("smoke: ")
    assert refused(doc(smoke='"/a\\r\\nHost: x"')).startswith("smoke: ")


def test_every_environment_can_have_settings():
    text = "{dev: {A: '1'}, qa: {A: '2'}, uat: , prod: {A: ''}}"
    assert read(doc(settings=text))["settings"] == {
        "dev": {"A": "1"}, "qa": {"A": "2"}, "uat": {}, "prod": {"A": ""}}
    assert read(doc(settings=""))["settings"] == {}


@pytest.mark.parametrize("name", [
    "a", "1A", "_A", "A-B", "'A B'", "A=B", "É", "A" * 51, "PORT", "TINYFORGE_ENV", "TINYFORGE_"])
def test_bad_names_of_settings(name):
    assert refused(doc(settings=f"{{dev: {{{name}: x}}}}")).startswith("settings.dev: ")


def test_good_names_of_settings():
    for name in ("A", "A_1", "PORTS", "TINYFORGE", "A" * 50):
        assert read(doc(settings=f"{{dev: {{{name}: x}}}}"))["settings"]["dev"] == {name: "x"}


def test_values_of_settings():
    def with_value(text):
        return doc(settings=f"{{qa: {{A: {text}}}}}")

    assert read(with_value("é" * 1000))["settings"]["qa"]["A"] == "é" * 1000
    for bad in ("x" * 1001, "[1]", "{B: c}", '"a\\nb"'):
        assert refused(with_value(bad)).startswith("settings.qa.A: ")


def test_at_most_50_settings_for_each_environment():
    def many(count):
        return "{" + ", ".join(f"A{n}: x" for n in range(count)) + "}"

    assert len(read(doc(settings=f"{{dev: {many(50)}, qa: {many(50)}}}"))["settings"]["qa"]) == 50
    assert refused(doc(settings=f"{{dev: {many(51)}}}")).startswith("settings.dev: ")


# --- in a commit ---------------------------------------------------------------------


@pytest.fixture
def find(tmp_path):
    """find(files): what the commit with these files says about deploying."""
    from test_web_pages import commit
    from tgit.repo import init

    repo = init(tmp_path / "work")
    return lambda files: module().find(repo, commit(repo, files))


PATH = b".tinyforge/deploy.yml"


def test_find(find):
    assert find({PATH: FULL, b"a": b"x"}) == WHOLE


@pytest.mark.parametrize("files", [
    {b"a": b"x"}, {b"deploy.yml": FULL}, {b".tinyforge": b"x"}, {b".tinyforge/ci.yml": b"x"}])
def test_a_commit_without_the_file(find, files):
    assert find(files) is None


def test_a_bad_file_a_folder_and_a_large_file(find):
    for files in ({PATH: b"x"}, {PATH + b"/a": b"x"}, {PATH: doc() + b"#" * 65536}):
        with pytest.raises(module().BadDeployFile):
            find(files)
