"""M6: when a merge is allowed (m6.md, section 5). Facts in, words out: no database, no files.

ada is the author. bob and cy may write, dee is an admin, eve may only read.
"""

from collections import namedtuple

import pytest

from forge.protection import Protection, Review, blocked, counting

Comparison = namedtuple("Comparison", "merge conflicts ahead behind base")

HEAD, OLD = "a" * 40, "b" * 40
CLEAN = Comparison("clean", [], 1, 0, "c" * 40)
ROLES = {"ada": "admin", "bob": "write", "cy": "write", "dee": "admin", "eve": "read"}


def review(user, verdict, commit=HEAD, role=""):
    return Review(user, verdict, commit, ROLES[user] if role == "" else role)


def yes(user, commit=HEAD, role=""):
    return review(user, "approve", commit, role)


def no(user, commit=HEAD, role=""):
    return review(user, "request changes", commit, role)


def back(user, commit=HEAD):
    return review(user, "withdraw", commit)


def ask(state="open", comparison=CLEAN, approvals=0, required=(), up_to_date=False,
        reviews=(), checks=None, head=HEAD, protected=True):
    protection = Protection(approvals, list(required), up_to_date) if protected else None
    return blocked(state, comparison, protection, list(reviews), checks or {}, head, "ada")


# --- without protection ------------------------------------------------------------


def test_a_clean_merge_is_not_blocked():
    assert ask(protected=False) == []


@pytest.mark.parametrize("state", ["merged", "closed"])
def test_an_ended_pull_request_is_only_not_open(state):
    conflict = CLEAN._replace(merge="conflicts", behind=3)
    assert ask(state, conflict, approvals=2, required=["tests"], up_to_date=True,
               reviews=[no("bob")]) == ["not open"]
    assert ask(state, None, protected=False, head=None) == ["not open"]


@pytest.mark.parametrize("merge", ["gone", "nothing", "impossible", "conflicts"])
@pytest.mark.parametrize("protected", [False, True])
def test_what_cannot_be_merged_says_why(merge, protected):
    assert ask(comparison=CLEAN._replace(merge=merge), protected=protected) == [merge]


def test_without_protection_reviews_and_being_behind_do_not_block():
    assert ask(comparison=CLEAN._replace(behind=5), reviews=[no("bob")],
               checks={"tests": "failure"}, protected=False) == []


# --- behind ------------------------------------------------------------------------


@pytest.mark.parametrize("behind, up_to_date, words", [
    (0, True, []), (1, True, ["behind"]), (1, False, []),
])
def test_behind_blocks_only_if_it_must_be_up_to_date(behind, up_to_date, words):
    assert ask(comparison=CLEAN._replace(behind=behind), up_to_date=up_to_date) == words


# --- approvals ---------------------------------------------------------------------


@pytest.mark.parametrize("need, reviews, enough", [
    (0, [], True),
    (1, [], False),
    (1, [yes("bob")], True),
    (1, [yes("dee")], True),
    (2, [yes("bob")], False),
    (2, [yes("bob"), yes("cy")], True),
    (2, [yes("bob"), yes("bob")], False),  # one person counts once
    (1, [yes("bob", OLD)], False),  # another commit was approved
    (1, [yes("bob", OLD), yes("bob")], True),
    (1, [yes("eve")], False),  # may only read
    (1, [yes("bob", role=None)], False),  # no longer a collaborator
    (1, [yes("ada")], False),  # the author
    (1, [yes("bob"), back("bob")], False),
    (1, [back("bob"), yes("bob")], True),
])
def test_approvals(need, reviews, enough):
    assert ask(approvals=need, reviews=reviews) == ([] if enough else ["approvals"])


# --- changes requested -------------------------------------------------------------


@pytest.mark.parametrize("reviews, blocks", [
    ([no("bob")], True),
    ([no("bob", OLD)], True),  # it stays through a later push
    ([no("bob", OLD), yes("bob")], False),
    ([no("bob", OLD), yes("bob", OLD)], False),  # taken back, though it approves nothing now
    ([no("bob"), back("bob")], False),
    ([yes("bob"), no("bob")], True),
    ([no("bob"), yes("cy")], True),  # nobody else can take it back
    ([no("eve")], False),
    ([no("bob", role="read")], False),  # an admin has lowered the role
    ([no("bob", role=None)], False),
    ([no("ada")], False),
])
def test_changes_requested(reviews, blocks):
    assert ask(reviews=reviews) == (["changes requested"] if blocks else [])


# --- checks ------------------------------------------------------------------------


@pytest.mark.parametrize("required, checks, passed", [
    ([], {}, True),
    ([], {"tests": "failure"}, True),  # reported, but not required
    (["tests"], {"tests": "success"}, True),
    (["tests"], {}, False),
    (["tests"], {"tests": "pending"}, False),
    (["tests"], {"tests": "failure"}, False),
    (["tests"], {"Tests": "success"}, False),
    (["tests", "lint"], {"tests": "success"}, False),
    (["tests", "lint"], {"tests": "success", "lint": "success", "x": "failure"}, True),
])
def test_checks(required, checks, passed):
    assert ask(required=required, checks=checks) == ([] if passed else ["checks"])


# --- all together ------------------------------------------------------------------


@pytest.mark.parametrize("merge", ["nothing", "impossible", "conflicts"])
def test_every_reason_is_listed_in_the_order_of_the_contract(merge):
    assert ask(comparison=CLEAN._replace(merge=merge, behind=2), approvals=1, required=["tests"],
               up_to_date=True, reviews=[no("bob")]) == [
        merge, "behind", "changes requested", "approvals", "checks"]


def test_a_source_that_is_gone_has_no_approvals():
    gone = Comparison("gone", [], 0, 0, None)
    assert ask(comparison=gone, approvals=1, reviews=[yes("bob")], head=None) == [
        "gone", "approvals"]


# --- which reviews count (the page shows it) ---------------------------------------


def test_counting_gives_the_newest_review_of_each_person_that_has_an_effect():
    reviews = [no("bob"), yes("cy", OLD), yes("dee"), yes("bob"), yes("eve"), yes("ada")]
    assert counting(reviews, HEAD, "ada") == [yes("bob"), yes("dee")]
    assert counting([yes("bob"), back("bob")], HEAD, "ada") == []
    assert counting([no("bob", OLD)], HEAD, "ada") == [no("bob", OLD)]
    assert counting([yes("bob")], None, "ada") == []
