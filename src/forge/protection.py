"""When a pull request may be merged: facts in, words out. No database, no files.
Only `check_push` at the end asks the database: may main be pushed to directly?

The invariant: a review has an effect only if it is its person's newest, that person may
write now, and they aren't the author. An approval also has to name the present head, so
nobody's approval covers commits they haven't seen.
"""

from collections import namedtuple

from forge.storage import Rejected

Protection = namedtuple("Protection", "approvals checks up_to_date")
Review = namedtuple("Review", "user verdict commit role")  # role: the person's role now, or None


def counting(reviews, head, author):
    """The reviews that have an effect now, at most one for each person. `reviews` is in
    the order they were written."""
    newest = {review.user: review for review in reviews}  # a later one replaces an earlier
    return [
        review for review in newest.values()
        if review.role in ("write", "admin") and review.user != author
        # An objection stays through later pushes: a small push must not brush it aside.
        and (review.verdict == "request changes"
             or review.verdict == "approve" and review.commit == head)
    ]


def blocked(state, comparison, protection, reviews, checks, head, author):
    """Every reason that stops the merge, in the order of the contract; [] means it may go.

    comparison: what `pulls.compare` gives, or one whose `merge` is "gone".
    protection: None if main isn't protected.
    checks: {name: newest state} of the head.
    """
    if state != "open":
        return ["not open"]
    words = [] if comparison.merge == "clean" else [comparison.merge]
    if protection is None:
        return words
    verdicts = [review.verdict for review in counting(reviews, head, author)]
    if protection.up_to_date and comparison.behind:
        words.append("behind")
    if "request changes" in verdicts:
        words.append("changes requested")
    if verdicts.count("approve") < protection.approvals:
        words.append("approvals")
    if any(checks.get(name) != "success" for name in protection.checks):
        words.append("checks")
    return words


def check_push(conn, repo_id, branch, main):
    """Raise unless `branch` may be moved by a push. It counts for everyone, admins too."""
    from forge import pulls_db  # here, as pulls_db.py imports this module

    if branch == main and pulls_db.find_protection(conn, repo_id):
        raise Rejected("protected")
