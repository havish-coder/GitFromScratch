"""M9: the tables of issues, and the numbers they share with pull requests (m9-issues.md)."""

import pytest
from psycopg import errors

from run_helpers import rows, together, tx

pytest_plugins = ["forge_fixtures"]

Check, Unique = errors.CheckViolation, errors.UniqueViolation
ForeignKey, NotNull = errors.ForeignKeyViolation, errors.NotNullViolation


@pytest.fixture
def shop(pool, password_hash):
    """The ids of ada and of her repos shop and other."""
    from forge import db

    ada = tx(pool, db.add_user, "ada", password_hash).id
    return ada, *(tx(pool, db.add_repo, ada, name).id for name in ("shop", "other"))


def issue(pool, repo, user, title="t"):
    from forge import issues_db

    return tx(pool, issues_db.add_issue, repo, user, title, "")


def pull(pool, repo, user, source):
    from forge import pulls_db

    return tx(pool, pulls_db.add_pull, repo, user, source, "t", "").number


ISSUE = "INSERT INTO issues (repo_id, number, author_id, title, body, state) VALUES "
NOTE = "INSERT INTO issue_notes (issue_id, user_id, kind, body, pull_id) VALUES "
FIX = "INSERT INTO fixes (pull_id, issue_id) VALUES "


@pytest.mark.parametrize("error, statement", [
    (Unique, ISSUE + "(%(repo)s, 1, %(ada)s, 't', '', 'open')"),
    (Check, ISSUE + "(%(repo)s, 0, %(ada)s, 't', '', 'open')"),
    (Check, ISSUE + "(%(repo)s, 9, %(ada)s, 't', '', 'merged')"),
    (ForeignKey, ISSUE + "(0, 9, %(ada)s, 't', '', 'open')"),
    (ForeignKey, ISSUE + "(%(repo)s, 9, 0, 't', '', 'open')"),
    (NotNull, ISSUE + "(%(repo)s, 9, %(ada)s, NULL, '', 'open')"),
    (Check, NOTE + "(%(issue)s, %(ada)s, 'merge', '', NULL)"),
    (Check, NOTE + "(%(issue)s, %(ada)s, 'close', 'text', NULL)"),
    (Check, NOTE + "(%(issue)s, %(ada)s, 'reopen', '', %(pull)s)"),
    (Check, NOTE + "(%(issue)s, %(ada)s, 'comment', 'text', %(pull)s)"),
    (ForeignKey, NOTE + "(0, %(ada)s, 'comment', 'text', NULL)"),
    (ForeignKey, NOTE + "(%(issue)s, %(ada)s, 'close', '', 0)"),
    (Unique, FIX + "(%(pull)s, %(issue)s), (%(pull)s, %(issue)s)"),
    (ForeignKey, FIX + "(%(pull)s, 0)"),
    (ForeignKey, FIX + "(0, %(issue)s)"),
])
def test_the_tables_refuse(pool, shop, error, statement):
    ada, repo, _ = shop
    issue(pool, repo, ada)
    pull(pool, repo, ada, "a")
    values = {"ada": ada, "repo": repo, "issue": rows(pool, "SELECT id FROM issues")[0]["id"],
              "pull": rows(pool, "SELECT id FROM pulls")[0]["id"]}
    with pytest.raises(error):
        tx(pool, lambda conn: conn.execute(statement, values))


def test_issues_and_pull_requests_share_one_row_of_numbers(pool, shop):
    ada, repo, other = shop
    assert [issue(pool, repo, ada), pull(pool, repo, ada, "a"), pull(pool, repo, ada, "b"),
            issue(pool, repo, ada), pull(pool, repo, ada, "c")] == [1, 2, 3, 4, 5]
    assert (pull(pool, other, ada, "a"), issue(pool, other, ada)) == (1, 2)


def test_many_of_both_at_once_get_their_own_numbers(pool, shop):
    ada, repo, _ = shop
    work = [lambda: issue(pool, repo, ada) for _ in range(4)]
    work += [lambda n=n: pull(pool, repo, ada, f"s{n}") for n in range(4)]
    assert sorted(together(*work)) == list(range(1, 9))


def test_a_second_open_pull_request_uses_up_no_number(pool, shop):
    from forge.db import Taken

    ada, repo, _ = shop
    pull(pool, repo, ada, "a")
    with pytest.raises(Taken):
        pull(pool, repo, ada, "a")
    assert issue(pool, repo, ada) == 2
