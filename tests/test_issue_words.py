"""M9: which issues a text fixes (m9-issues.md, section 4). No database."""

import time

import pytest


def fixed(*texts):
    from forge.issues_db import fixed_numbers

    return fixed_numbers(*texts)


@pytest.mark.parametrize("word", [
    "close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved",
    "Fixes", "CLOSES"])
def test_the_words(word):
    assert fixed(f"This {word} #12.") == [12]


@pytest.mark.parametrize("text, numbers", [
    ("", []), ("#12", []), ("see #12", []), ("fixing #12", []), ("fixes 12", []),
    ("fixes#12", []), ("fixes: #12", []), ("fixes\n#12", []), ("fixes  \t#12", [12]),
    ("prefixes #12", []), ("un_fixes #12", []), ("9fixes #12", []), ("\u00e9fixes #12", []),
    ("(fixes #12)", [12]), ("fixes #12a", []), ("fixes #12_", []), ("fixes #12\u00e9", []),
    ("fixes #12, #13", [12]), ("Fixes #3, fixes #4", [3, 4]), ("fixes #4 closes #3", [4, 3]),
    ("fixes #0", []), ("fixes #012", []), ("fixes #\u0661", []), ("fixes #-1", []),
    ("fixes #999999999", [999999999]), ("fixes #1234567890", []),
    ("fixes other/repo#12", []), ("fixes #3 fixes #3", [3]),
])
def test_what_counts(text, numbers):
    assert fixed(text) == numbers


def test_title_and_text_each_stand_alone():
    assert fixed("fixes #2", "closes #1 and fixes #2") == [2, 1]
    assert fixed("fixes", " #1") == fixed("it fixes ", "#1") == []


def test_only_the_first_twenty_different_ones():
    text = " ".join(f"fixes #{n} fixes #{n}" for n in range(1, 30))
    assert fixed(text) == list(range(1, 21))


@pytest.mark.parametrize("piece", ["fixes ", "fixes", "fixes" + " " * 1000, " ", "fixes #1a ",
                                   "fixes #111111111", "f"])
def test_hostile_texts_cost_little(piece):
    text = (piece * 65536)[:65536]
    start = time.perf_counter()
    fixed(text)
    assert time.perf_counter() - start < 0.5
