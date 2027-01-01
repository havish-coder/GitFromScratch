"""M6: the tables of pull requests and their queries (`forge.pulls_db`, m6.md section 2).

Everything runs against a real PostgreSQL, in the run's own database (`forge_fixtures.py`).
"""

import threading
from collections import namedtuple
from datetime import datetime, timezone

import pytest
from psycopg import errors

import forge.db as db
from forge.protection import Protection, blocked

pytest_plugins = ["forge_fixtures"]

HASH = "scrypt$32768$8$3$" + "ab" * 16 + "$" + "cd" * 32
A, B, C = "a" * 40, "b" * 40, "c" * 40
TABLES = ["pulls", "reviews", "comments", "checks", "protections"]
Shop = namedtuple("Shop", "ada bob cyd repo other")


@pytest.fixture
def q():
    from forge import pulls_db

    return pulls_db


def make_shop(conn):
    """ada owns two repos; bob may write in the first one, cyd is a stranger."""
    ada, bob, cyd = (db.add_user(conn, name, HASH) for name in ("ada", "bob", "cyd"))
    repo, other = (db.add_repo(conn, ada.id, name) for name in ("shop", "other"))
    db.set_role(conn, repo.id, bob.id, "write")
    return Shop(ada, bob, cyd, repo, other)


@pytest.fixture
def shop(conn):
    return make_shop(conn)


@pytest.fixture
def pull(conn, shop, q):
    return q.add_pull(conn, shop.repo.id, shop.ada.id, "story-a", "Story A", "text")


@pytest.fixture
def shared(pool):
    """The shop, committed, for tests with several connections."""
    with pool.connection() as conn:
        return make_shop(conn)


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def waits_for(pool, holder, work):
    """Run work(conn) on a second connection while `holder` has its locks, then commit
    `holder`. Returns (did it have to wait, what it returned). `work` is committed too."""
    done = []

    def run():
        try:
            with pool.connection() as conn:
                conn.execute("SET LOCAL lock_timeout = '10s'")
                done.append(work(conn))
        except Exception as error:
            done.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(0.7)
    waited = not done
    holder.commit()
    thread.join(15)
    assert done, "it still waits"
    if isinstance(done[0], Exception):
        raise done[0]
    return waited, done[0]


# --- what the tables refuse ---------------------------------------------------------


@pytest.fixture
def rows(conn, shop):
    pull = conn.execute(
        "INSERT INTO pulls (repo_id, number, author_id, source, title, body)"
        " VALUES (%s, 1, %s, 's', 't', '') RETURNING id", (shop.repo.id, shop.ada.id),
    ).fetchone()[0]
    conn.execute("INSERT INTO protections VALUES (%s, 1, '{}', false)", (shop.repo.id,))
    return {"ada": shop.ada.id, "repo": shop.repo.id, "other": shop.other.id, "pull": pull,
            "nobody": 999_999_999, "a": A, "b": B, "c": C}


OPEN = "INSERT INTO pulls (repo_id, number, author_id, source, title, body) VALUES "
ENDED = ("INSERT INTO pulls (repo_id, number, author_id, source, title, body,"
         " state, ended, ended_by, base, head, made) VALUES (%(repo)s, 2, %(ada)s, 's', 't', '', ")
REVIEW = "INSERT INTO reviews (pull_id, user_id, commit, verdict, body) VALUES "
COMMENT = "INSERT INTO comments (pull_id, user_id, commit, path, side, line, body) VALUES "
CHECK = "INSERT INTO checks (repo_id, commit, name, state, user_id) VALUES "
PROTECT = "INSERT INTO protections (repo_id, approvals, checks, up_to_date) VALUES "

Check, Unique = errors.CheckViolation, errors.UniqueViolation
ForeignKey, NotNull = errors.ForeignKeyViolation, errors.NotNullViolation

REFUSED = [
    (Unique, OPEN + "(%(repo)s, 1, %(ada)s, 'other', 't', '')"),  # the number
    (Unique, OPEN + "(%(repo)s, 2, %(ada)s, 's', 't', '')"),  # a second open one of a source
    (Check, OPEN + "(%(repo)s, 0, %(ada)s, 'x', 't', '')"),
    (ForeignKey, OPEN + "(%(nobody)s, 1, %(ada)s, 'x', 't', '')"),
    (ForeignKey, OPEN + "(%(repo)s, 2, %(nobody)s, 'x', 't', '')"),
    (NotNull, OPEN + "(%(repo)s, 2, %(ada)s, NULL, 't', '')"),
    (NotNull, OPEN + "(%(repo)s, 2, %(ada)s, 'x', NULL, '')"),
    (NotNull, OPEN + "(%(repo)s, 2, %(ada)s, 'x', 't', NULL)"),
    (Check, ENDED + "'done', now(), %(ada)s, NULL, NULL, NULL)"),
    (Check, ENDED + "'closed', NULL, %(ada)s, NULL, NULL, NULL)"),  # ended, but when?
    (Check, ENDED + "'open', now(), NULL, NULL, NULL, NULL)"),
    (Check, ENDED + "'merged', now(), %(ada)s, %(a)s, %(b)s, NULL)"),  # merged into what?
    (Check, ENDED + "'merged', now(), %(ada)s, NULL, %(b)s, %(c)s)"),
    (Check, ENDED + "'merged', now(), %(ada)s, %(a)s, NULL, %(c)s)"),
    (Check, ENDED + "'merged', now(), NULL, %(a)s, %(b)s, %(c)s)"),
    (Check, ENDED + "'closed', now(), %(ada)s, %(a)s, %(b)s, %(c)s)"),  # closed, yet merged
    (Check, ENDED + "'closed', now(), %(ada)s, 'main', %(b)s, NULL)"),
    (Check, ENDED + "'closed', now(), %(ada)s, %(a)s, repeat('g', 40), NULL)"),
    (Check, ENDED + "'merged', now(), %(ada)s, %(a)s, %(b)s, repeat('c', 39))"),
    (Check, REVIEW + "(%(pull)s, %(ada)s, %(a)s, 'fine', '')"),
    (Check, REVIEW + "(%(pull)s, %(ada)s, 'HEAD', 'approve', '')"),
    (NotNull, REVIEW + "(%(pull)s, %(ada)s, NULL, 'approve', '')"),
    (ForeignKey, REVIEW + "(%(nobody)s, %(ada)s, %(a)s, 'approve', '')"),
    (Check, COMMENT + "(%(pull)s, %(ada)s, %(a)s, 'f', NULL, NULL, 'x')"),
    (Check, COMMENT + "(%(pull)s, %(ada)s, %(a)s, 'f', 'new', NULL, 'x')"),
    (Check, COMMENT + "(%(pull)s, %(ada)s, %(a)s, NULL, 'new', 1, 'x')"),
    (Check, COMMENT + "(%(pull)s, %(ada)s, %(a)s, 'f', 'left', 1, 'x')"),
    (Check, COMMENT + "(%(pull)s, %(ada)s, %(a)s, 'f', 'new', 0, 'x')"),
    (Check, COMMENT + "(%(pull)s, %(ada)s, 'x', NULL, NULL, NULL, 'x')"),
    (Check, CHECK + "(%(repo)s, %(a)s, 'tests', 'green', %(ada)s)"),
    (Check, CHECK + "(%(repo)s, 'x', 'tests', 'success', %(ada)s)"),
    (Unique, PROTECT + "(%(repo)s, 1, '{}', false)"),
    (Check, PROTECT + "(%(other)s, -1, '{}', false)"),
    (Check, PROTECT + "(%(other)s, 11, '{}', false)"),
    (NotNull, PROTECT + "(%(other)s, 1, NULL, false)"),
]


@pytest.mark.parametrize("error, statement", REFUSED)
def test_the_tables_refuse(conn, rows, error, statement):
    before = [count(conn, table) for table in TABLES]
    with pytest.raises(error):
        with conn.transaction():
            conn.execute(statement, rows)
    assert [count(conn, table) for table in TABLES] == before


@pytest.mark.parametrize("statement", [
    OPEN + "(%(other)s, 1, %(ada)s, 's', 't', '')",  # numbers and sources are per repo
    ENDED + "'closed', now(), %(ada)s, NULL, NULL, NULL)",  # the source was gone
    ENDED + "'closed', now(), %(ada)s, %(a)s, %(b)s, NULL)",
    ENDED + "'merged', now(), %(ada)s, %(a)s, %(b)s, %(c)s)",
    COMMENT + "(%(pull)s, %(ada)s, %(a)s, 'f', 'old', 1, 'x')",
    PROTECT + "(%(other)s, 0, '{}', false)",
    PROTECT + "(%(other)s, 10, '{tests,lint}', true)",
])
def test_the_tables_accept(conn, rows, statement):
    assert conn.execute(statement, rows).rowcount == 1


def test_a_database_from_before_gets_the_new_tables(pool, shared):
    tables = [*TABLES, "issues", "issue_notes", "fixes"]  # the last three came with M9
    with pool.connection() as conn:
        conn.execute(f"DROP TABLE {', '.join(tables)}")
    db.create_schema(pool)
    with pool.connection() as conn:
        assert [count(conn, table) for table in tables] == [0] * len(tables)
        assert db.find_user(conn, "ada") == (shared.ada, HASH)


# --- opening and finding ------------------------------------------------------------


def test_a_new_pull_request(conn, shop, pull, q):
    assert pull == q.Pull(
        pull.id, shop.repo.id, 1, shop.ada, "story-a", "Story A", "text", "open", pull.opened,
        None, None, None, None, None)
    assert abs((datetime.now(timezone.utc) - pull.opened).total_seconds()) < 60
    assert q.find_pull(conn, shop.repo.id, 1) == pull
    assert q.find_pull(conn, shop.repo.id, 1, lock=True) == pull


@pytest.mark.parametrize("number", [0, -1, 2, 2**31, 2**63, 10**30])
def test_an_unknown_number_is_none(conn, shop, pull, q, number):
    assert q.find_pull(conn, shop.repo.id, number) is None
    assert q.find_pull(conn, shop.repo.id, number, lock=True) is None


def test_a_number_of_another_repo_is_none(conn, shop, pull, q):
    assert q.find_pull(conn, shop.other.id, 1) is None


def test_numbers_count_per_repo_and_go_on_after_a_close(conn, shop, pull, q):
    q.close_pull(conn, pull.id, shop.ada.id, None, None)
    numbers = [
        q.add_pull(conn, repo.id, shop.bob.id, source, "t", "").number
        for repo, source in [(shop.repo, "story-a"), (shop.repo, "b"), (shop.other, "b")]]
    assert numbers == [2, 3, 1]


def test_a_second_open_one_of_a_source_is_taken_and_costs_no_number(conn, shop, pull, q):
    with pytest.raises(db.Taken):
        q.add_pull(conn, shop.repo.id, shop.bob.id, "story-a", "again", "")
    assert q.add_pull(conn, shop.repo.id, shop.bob.id, "b", "t", "").number == 2


def test_the_second_of_two_at_once_waits_and_gets_the_next_number(pool, shared, q):
    with pool.connection() as first:
        one = q.add_pull(first, shared.repo.id, shared.ada.id, "a", "t", "")
        waited, two = waits_for(
            pool, first, lambda c: q.add_pull(c, shared.repo.id, shared.bob.id, "b", "t", ""))
    assert (waited, one.number, two.number) == (True, 1, 2)


def test_opening_does_not_hold_up_the_push_log(pool, shared, q):
    with pool.connection() as first:
        q.add_pull(first, shared.repo.id, shared.ada.id, "a", "t", "")
        waited, _ = waits_for(pool, first, lambda c: db.add_push(
            c, shared.repo.id, shared.ada.id, "main", None, A, False))
    assert not waited


# --- the list -----------------------------------------------------------------------


def test_the_list(conn, shop, q):
    pulls = [q.add_pull(conn, shop.repo.id, shop.ada.id, f"s{n}", f"t{n}", "") for n in range(5)]
    q.add_pull(conn, shop.other.id, shop.ada.id, "elsewhere", "t", "")
    q.close_pull(conn, pulls[1].id, shop.bob.id, A, B)
    q.plan_merge(conn, pulls[3].id, shop.bob.id, A, B, C)
    q.finish_merge(conn, pulls[3].id)

    def numbers(state, before=None, limit=50):
        return [p.number for p in q.list_pulls(conn, shop.repo.id, state, before, limit)]

    assert numbers("open") == [5, 3, 1]
    assert (numbers("closed"), numbers("merged")) == ([2], [4])
    assert numbers("all") == [5, 4, 3, 2, 1]
    assert numbers("all", before=4) == [3, 2, 1]
    assert numbers("open", before=5, limit=1) == [3]
    assert numbers("all", before=10**30) == [5, 4, 3, 2, 1]
    assert numbers("all", before=1) == []
    assert q.list_pulls(conn, shop.repo.id, "open", None, 1) == [
        q.Short(5, "t4", "ada", "s4", "open", pulls[4].opened)]


# --- merging and closing ------------------------------------------------------------


def test_a_plan_is_saved_and_then_finished(conn, shop, pull, q):
    assert q.planned(conn, shop.repo.id) == []
    q.plan_merge(conn, pull.id, shop.bob.id, A, B, C)
    planned = pull._replace(ended_by=shop.bob, base=A, head=B, made=C)
    assert q.find_pull(conn, shop.repo.id, 1) == planned
    assert q.planned(conn, shop.repo.id) == [planned]
    assert q.planned(conn, shop.other.id) == []
    q.finish_merge(conn, pull.id)
    merged = q.find_pull(conn, shop.repo.id, 1)
    assert merged == planned._replace(state="merged", ended=merged.ended)
    assert merged.ended >= merged.opened
    assert q.planned(conn, shop.repo.id) == []


def test_a_cleared_plan_leaves_nothing(conn, shop, pull, q):
    q.plan_merge(conn, pull.id, shop.bob.id, A, B, C)
    q.clear_plan(conn, pull.id)
    assert q.find_pull(conn, shop.repo.id, 1) == pull


@pytest.mark.parametrize("base, head", [(A, B), (None, None)])
def test_closing(conn, shop, pull, q, base, head):
    q.close_pull(conn, pull.id, shop.bob.id, base, head)
    closed = q.find_pull(conn, shop.repo.id, 1)
    assert closed == pull._replace(
        state="closed", ended=closed.ended, ended_by=shop.bob, base=base, head=head)
    assert closed.ended is not None


def test_one_with_a_plan_is_not_closed(conn, shop, pull, q):
    """The merge may have happened: `settle` has to decide first."""
    q.plan_merge(conn, pull.id, shop.bob.id, A, B, C)
    with pytest.raises(Check), conn.transaction():
        q.close_pull(conn, pull.id, shop.ada.id, A, B)
    assert q.find_pull(conn, shop.repo.id, 1).made == C


def test_one_without_a_plan_is_not_finished(conn, pull, q):
    with pytest.raises(Check):
        q.finish_merge(conn, pull.id)


@pytest.mark.parametrize("end", ["merged", "closed"])
@pytest.mark.parametrize("action", ["plan", "clear", "finish", "close"])
def test_an_ended_one_never_changes(conn, shop, pull, q, end, action):
    neighbour = q.add_pull(conn, shop.repo.id, shop.ada.id, "b", "t", "")
    if end == "merged":
        q.plan_merge(conn, pull.id, shop.bob.id, A, B, C)
        q.finish_merge(conn, pull.id)
    else:
        q.close_pull(conn, pull.id, shop.bob.id, A, B)
    before = q.find_pull(conn, shop.repo.id, 1)
    with pytest.raises(q.NotOpen):
        {
            "plan": lambda: q.plan_merge(conn, pull.id, shop.ada.id, B, C, A),
            "clear": lambda: q.clear_plan(conn, pull.id),
            "finish": lambda: q.finish_merge(conn, pull.id),
            "close": lambda: q.close_pull(conn, pull.id, shop.ada.id, None, None),
        }[action]()
    assert q.find_pull(conn, shop.repo.id, 1) == before
    assert q.find_pull(conn, shop.repo.id, 2) == neighbour


def opened(pool, q, shop):
    with pool.connection() as conn:
        return q.add_pull(conn, shop.repo.id, shop.ada.id, "a", "t", "")


def test_a_locked_find_waits_and_sees_the_new_state_whole(pool, shared, q):
    pull = opened(pool, q, shared)
    with pool.connection() as first:
        q.close_pull(first, pull.id, shared.bob.id, A, B)
        waited, found = waits_for(
            pool, first, lambda c: q.find_pull(c, shared.repo.id, 1, lock=True))
    assert waited
    assert (found.state, found.ended_by, found.base, found.head) == ("closed", shared.bob, A, B)


def test_a_review_cannot_slip_in_beside_a_locked_pull_request(pool, shared, q):
    """A merge checks the reviews under this lock. One being written must be over by then."""
    pull = opened(pool, q, shared)
    with pool.connection() as merger:
        q.find_pull(merger, shared.repo.id, 1, lock=True)
        waited, _ = waits_for(pool, merger, lambda c: q.add_review(
            c, pull.id, shared.bob.id, A, "request changes", ""))
    assert waited
    with pool.connection() as reviewer:
        q.add_review(reviewer, pull.id, shared.bob.id, B, "approve", "")

        def merge(conn):
            q.find_pull(conn, shared.repo.id, 1, lock=True)
            return q.reviews_of(conn, pull.id)

        waited, reviews = waits_for(pool, reviewer, merge)
    assert waited and [r.verdict for r in reviews] == ["approve"]


# --- reviews ------------------------------------------------------------------------


def test_only_the_newest_review_of_each_person(conn, shop, pull, q):
    db.set_role(conn, shop.repo.id, shop.cyd.id, "read")
    q.add_review(conn, pull.id, shop.bob.id, A, "request changes", "no")
    q.add_review(conn, pull.id, shop.cyd.id, A, "approve", "")
    last = q.add_review(conn, pull.id, shop.bob.id, B, "approve", "caf\u00e9\n")
    assert last == q.Review("bob", "approve", B, "write", "caf\u00e9\n", last.created)
    other = q.add_pull(conn, shop.repo.id, shop.ada.id, "b", "t", "")
    q.add_review(conn, other.id, shop.ada.id, C, "withdraw", "")
    assert [(r.user, r.verdict, r.commit, r.role) for r in q.reviews_of(conn, pull.id)] == [
        ("cyd", "approve", A, "read"), ("bob", "approve", B, "write")]
    assert q.reviews_of(conn, pull.id)[1] == last
    assert [(r.user, r.role) for r in q.reviews_of(conn, other.id)] == [("ada", "admin")]


def test_a_review_shows_the_role_of_today(conn, shop, pull, q):
    q.add_review(conn, pull.id, shop.bob.id, A, "approve", "")
    db.set_role(conn, shop.other.id, shop.bob.id, "admin")  # another repo says nothing here
    for role in ("admin", "read", None):
        db.set_role(conn, shop.repo.id, shop.bob.id, role)
        assert [r.role for r in q.reviews_of(conn, pull.id)] == [role]


# --- comments -----------------------------------------------------------------------


def test_comments_come_in_the_order_they_were_written(conn, shop, pull, q):
    one = q.add_comment(conn, pull.id, shop.bob.id, A, "all of it")
    two = q.add_comment(conn, pull.id, shop.ada.id, B, "here", "d/caf\u00e9.py", "new", 12)
    assert one == q.Comment(one.id, "bob", A, None, None, None, "all of it", one.created)
    assert two == q.Comment(
        two.id, "ada", B, "d/caf\u00e9.py", "new", 12, "here", two.created)
    other = q.add_pull(conn, shop.repo.id, shop.ada.id, "b", "t", "")
    assert q.comments_of(conn, pull.id) == [one, two]
    assert q.comments_of(conn, other.id) == []


# --- checks and the protection ------------------------------------------------------


def test_the_newest_result_of_each_check(conn, shop, q):
    for repo, commit, name, state in [
        (shop.repo, A, "tests", "pending"), (shop.repo, A, "Lint", "success"),
        (shop.repo, A, "tests", "success"), (shop.repo, A, "tests", "failure"),
        (shop.repo, B, "tests", "success"), (shop.other, A, "build", "success"),
    ]:
        check = q.add_check(conn, repo.id, commit, name, state, shop.ada.id)
        assert check == q.Check(name, state, "ada", check.created)
    assert q.checks_of(conn, shop.repo.id, A) == {"Lint": "success", "tests": "failure"}
    assert list(q.checks_of(conn, shop.repo.id, A)) == ["Lint", "tests"]
    assert q.checks_of(conn, shop.repo.id, C) == {}


def test_the_protection_is_saved_changed_and_taken_away(conn, shop, q):
    assert q.find_protection(conn, shop.repo.id) is None
    for wanted in [
        Protection(1, ["tests", "a, \"b\" {c}", "NULL"], True), Protection(0, [], False), None, None
    ]:
        q.set_protection(conn, shop.repo.id, wanted)
        assert q.find_protection(conn, shop.repo.id) == wanted
        assert q.find_protection(conn, shop.other.id) is None


def test_what_comes_out_fits_the_rules(conn, shop, pull, q):
    """The rows go into `blocked` as they are."""
    q.set_protection(conn, shop.repo.id, Protection(1, ["tests"], False))
    clean = namedtuple("Comparison", "merge conflicts ahead behind base")("clean", [], 1, 0, A)

    def words():
        found = q.find_pull(conn, shop.repo.id, 1)
        return blocked(
            found.state, clean, q.find_protection(conn, shop.repo.id),
            q.reviews_of(conn, pull.id), q.checks_of(conn, shop.repo.id, B), B, found.author.name)

    q.add_review(conn, pull.id, shop.ada.id, B, "approve", "")  # her own: no effect
    assert words() == ["approvals", "checks"]
    q.add_review(conn, pull.id, shop.bob.id, B, "approve", "")
    q.add_check(conn, shop.repo.id, B, "tests", "success", shop.ada.id)
    assert words() == []
    q.close_pull(conn, pull.id, shop.ada.id, A, B)
    assert words() == ["not open"]


def test_no_function_commits(pool, conn, shop, q):
    pull = q.add_pull(conn, shop.repo.id, shop.ada.id, "a", "t", "")
    q.add_review(conn, pull.id, shop.bob.id, A, "approve", "")
    q.add_comment(conn, pull.id, shop.bob.id, A, "x")
    q.add_check(conn, shop.repo.id, A, "tests", "success", shop.ada.id)
    q.set_protection(conn, shop.repo.id, Protection(1, [], False))
    q.plan_merge(conn, pull.id, shop.ada.id, A, B, C)
    q.clear_plan(conn, pull.id)
    q.plan_merge(conn, pull.id, shop.ada.id, A, B, C)
    q.finish_merge(conn, pull.id)
    second = q.add_pull(conn, shop.repo.id, shop.ada.id, "a", "t", "")
    q.close_pull(conn, second.id, shop.ada.id, None, None)
    with pool.connection() as other:
        assert [count(other, table) for table in ["users", *TABLES]] == [0] * 6
    conn.rollback()
    assert [count(conn, table) for table in ["users", *TABLES]] == [0] * 6
