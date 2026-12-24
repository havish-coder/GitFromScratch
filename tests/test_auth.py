"""M5: forge.auth, the name and password rules, password hashes and login tokens.

The first half needs no database. The second half uses `conn` and `pool` from
tests/forge_fixtures.py, which need the PostgreSQL container.
"""

import hashlib
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from forge import db
from forge.auth import (
    BadName,
    BadPassword,
    check_repo_name,
    check_user_name,
    hash_password,
    log_in,
    log_out,
    password_matches,
    sign_up,
    who,
)
from forge.db import Taken, User

pytest_plugins = ["forge_fixtures"]

# Kept here because some tests replace hashlib.scrypt.
REAL_SCRYPT = hashlib.scrypt

PASSWORD = "correct horse battery"
WRONG = "correct horse batterz"


class NoConnection:
    """Stands where a connection goes; any use of it fails the test."""

    def __getattr__(self, attribute):
        pytest.fail(f"the connection was used: .{attribute}")


class Reached(Exception):
    """Raised by a fake scrypt to show that the code got as far as hashing."""


def cheap_stored_text(password):
    """A stored password made by the test itself, with small parameters."""
    salt = bytes(range(16))
    digest = REAL_SCRYPT(password.encode(), salt=salt, n=1024, r=8, p=1, dklen=32)
    return f"scrypt$1024$8$1${salt.hex()}${digest.hex()}"


def record_scrypt_calls(monkeypatch):
    """Keep (n, r, p) of every hash, and still do the real work."""
    calls = []

    def recording_scrypt(*args, **kwargs):
        calls.append((kwargs["n"], kwargs["r"], kwargs["p"]))
        return REAL_SCRYPT(*args, **kwargs)

    monkeypatch.setattr(hashlib, "scrypt", recording_scrypt)
    return calls


def run_threads(*targets):
    """Run each target in its own thread. A hang or an error fails the test."""
    errors = []

    def guarded(target):
        try:
            target()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=guarded, args=(t,), daemon=True) for t in targets]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 30
    for thread in threads:
        thread.join(timeout=max(0, deadline - time.monotonic()))
    assert not any(thread.is_alive() for thread in threads), "a thread is stuck"
    assert errors == []


# ---------------------------------------------------------------- no database

# Good or bad for both users and repos.
GOOD_NAMES = ["a", "7", "ada", "ada-lovelace", "r2-d2", "a" * 39]

BAD_NAMES = [
    "",
    "a" * 40,
    "Ada",
    "ADA",
    "-ada",
    "ada-",
    ".ada",
    "ada.",
    "_ada",
    "ada_",
    ".",
    "..",
    "a..b",
    ".git",
    "shop.git",
    "shop.lock",
    "shop\n",
    " shop",
    "my shop",
    "a/b",
    "a\\b",
    "con",
    "nul",
    "prn",
    "aux",
    "com1",
    "lpt1",
    "ad\u00e1",  # a letter that isn't ASCII
    "\uff41da",  # a full-width a
    "\u212a",  # the Kelvin sign: lower() turns it into k
    "v\u0663",  # an Arabic digit: \d matches it
    "a\x00b",
    "a\ud800b",  # a lone surrogate
]


@pytest.mark.parametrize("name", GOOD_NAMES)
def test_a_good_name_passes_for_users_and_repos(name):
    check_user_name(name)
    check_repo_name(name)


@pytest.mark.parametrize("name", BAD_NAMES, ids=ascii)
def test_a_bad_name_is_refused_for_users_and_repos(name):
    with pytest.raises(BadName):
        check_user_name(name)
    with pytest.raises(BadName):
        check_repo_name(name)


@pytest.mark.parametrize("name", ["a.b", "a_b", "my_shop.py"])
def test_dot_and_underscore_are_for_repos_only(name):
    check_repo_name(name)
    with pytest.raises(BadName):
        check_user_name(name)


@pytest.mark.parametrize(
    "name", ["api", "login", "logout", "new", "settings", "assets", "static"]
)
def test_a_reserved_word_is_refused_as_user_name_but_fine_for_a_repo(name):
    check_repo_name(name)
    with pytest.raises(BadName):
        check_user_name(name)


@pytest.mark.parametrize("name", ["con.txt", "nul.tar", "com1.py"])
def test_a_windows_device_name_with_an_ending_is_refused_for_a_repo(name):
    with pytest.raises(BadName):
        check_repo_name(name)


@pytest.mark.parametrize("check", [check_user_name, check_repo_name])
def test_bad_name_text_never_repeats_the_input(check):
    with pytest.raises(BadName) as caught:
        check("Zyxwvut-Quokka")
    assert str(caught.value), "the text should name the rule"
    assert "quokka" not in str(caught.value).lower()
    assert "quokka" not in repr(caught.value.args).lower()


def test_hash_password_text_holds_the_scheme_and_parameters():
    scheme, n, r, p, salt, digest = hash_password(PASSWORD).split("$")
    assert (scheme, n, r, p) == ("scrypt", "32768", "8", "3")
    assert len(bytes.fromhex(salt)) == 16
    assert len(bytes.fromhex(digest)) == 32
    assert salt == salt.lower() and digest == digest.lower()


def test_two_hashes_of_one_password_differ():
    first = hash_password(PASSWORD).split("$")
    second = hash_password(PASSWORD).split("$")
    assert first[4] != second[4]  # salt
    assert first[5] != second[5]  # hash


def test_hash_password_agrees_with_hashlib_scrypt():
    password = "p\u00e4ssw\u00f6rd \u65e5\u672c\u8a9e"
    _, n, r, p, salt, digest = hash_password(password).split("$")
    expected = REAL_SCRYPT(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt),
        n=int(n),
        r=int(r),
        p=int(p),
        maxmem=64 * 1024 * 1024,
        dklen=32,
    )
    assert digest == expected.hex()


@pytest.mark.parametrize(
    "password", [PASSWORD, "p\u00e4ssw\u00f6rd \u65e5\u672c\u8a9e"], ids=ascii
)
def test_password_matches_only_the_right_password(password):
    stored = hash_password(password)
    assert password_matches(password, stored) is True
    assert password_matches("something else", stored) is False
    assert password_matches(password[:-1] + "!", stored) is False


def test_password_matches_uses_the_parameters_in_the_text():
    stored = cheap_stored_text(PASSWORD)
    assert password_matches(PASSWORD, stored) is True
    assert password_matches(WRONG, stored) is False


def test_at_most_four_hashes_run_at_once(monkeypatch):
    stored = cheap_stored_text(PASSWORD)
    lock = threading.Lock()
    barrier = threading.Barrier(12, timeout=10)
    running = highest = calls = 0

    def counting_scrypt(*args, **kwargs):
        nonlocal running, highest, calls
        with lock:
            running += 1
            calls += 1
            highest = max(highest, running)
        time.sleep(0.2)
        with lock:
            running -= 1
        return bytes(kwargs.get("dklen", 64))

    monkeypatch.setattr(hashlib, "scrypt", counting_scrypt)

    def hashing():
        barrier.wait()
        hash_password(PASSWORD)

    def matching():
        barrier.wait()
        password_matches(PASSWORD, stored)

    run_threads(*[hashing, matching] * 6)
    assert calls == 12
    assert highest == 4


def test_a_failing_hash_gives_its_slot_back(monkeypatch):
    stored = cheap_stored_text(PASSWORD)

    def broken_scrypt(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(hashlib, "scrypt", broken_scrypt)

    def five_failures_of_each():
        for _ in range(5):
            with pytest.raises(Reached):
                hash_password(PASSWORD)
            with pytest.raises(Reached):
                password_matches(PASSWORD, stored)

    run_threads(five_failures_of_each)  # a lost slot would block the fifth call


@pytest.mark.parametrize(
    "password",
    [
        "",
        "Zebra42",  # 7 characters
        "\u00e4" * 7,  # 7 characters, 14 bytes
        "Zebra42-Quokka" + "x" * 187,  # 201 characters
        "Zebra42-\ud800-Quokka",  # a lone surrogate, length is fine
    ],
    ids=["empty", "7", "7-non-ascii", "201", "surrogate"],
)
def test_sign_up_refuses_a_bad_password_before_the_database(password):
    with pytest.raises(BadPassword) as caught:
        sign_up(NoConnection(), "ada", password)
    assert str(caught.value), "the text should name the rule"
    for secret in ["Zebra42", "Quokka", "\u00e4" * 7]:
        assert secret not in str(caught.value)
        assert secret not in repr(caught.value.args)


@pytest.mark.parametrize(
    "password",
    ["x" * 8, "x" * 200, "\u00e4" * 200],
    ids=["8", "200", "200-non-ascii"],
)
def test_sign_up_takes_a_password_of_8_to_200_characters(monkeypatch, password):
    def stop_at_scrypt(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(hashlib, "scrypt", stop_at_scrypt)
    with pytest.raises(Reached):  # it hashes, and has not touched the connection yet
        sign_up(NoConnection(), "ada", password)


@pytest.mark.parametrize(
    "name", ["", "Ada", "a.b", "api", "shop\n", "a\ud800b"], ids=ascii
)
def test_sign_up_refuses_a_bad_name_before_the_database(name):
    with pytest.raises(BadName):
        sign_up(NoConnection(), name, PASSWORD)


@pytest.mark.parametrize(
    "name, password",
    [
        ("Ada", PASSWORD),
        ("", PASSWORD),
        ("a\x00b", PASSWORD),
        ("a\ud800b", PASSWORD),
        ("ada", "short"),
        ("ada", "x" * 201),
        ("ada", "abcd\ud800efgh"),
    ],
    ids=ascii,
)
def test_log_in_with_input_that_breaks_the_rules_is_none(name, password):
    assert log_in(NoConnection(), name, password) is None


def test_log_in_hashes_once_for_an_unknown_name_as_for_a_wrong_password(monkeypatch):
    ada = (User(1, "ada"), hash_password(PASSWORD))
    monkeypatch.setattr(db, "find_user", lambda conn, name: ada if name == "ada" else None)
    monkeypatch.setattr(db, "add_token", lambda *args: pytest.fail("a token was stored"))
    calls = record_scrypt_calls(monkeypatch)

    assert log_in(NoConnection(), "ada", WRONG) is None
    assert calls == [(32768, 8, 3)]

    calls.clear()
    assert log_in(NoConnection(), "bob", WRONG) is None
    assert calls == [(32768, 8, 3)]


def test_log_in_stores_the_sha256_of_the_token_for_30_days(monkeypatch):
    ada = (User(7, "ada"), cheap_stored_text(PASSWORD))
    stored = []
    monkeypatch.setattr(db, "find_user", lambda conn, name: ada)
    def keep(conn, user_id, token_hash, expires):
        stored.append((user_id, token_hash, expires))

    monkeypatch.setattr(db, "add_token", keep)

    token = log_in(NoConnection(), "ada", PASSWORD)

    [(user_id, token_hash, expires)] = stored
    assert user_id == 7
    assert token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in repr(stored)
    ahead = expires - datetime.now(timezone.utc)
    assert abs(ahead - timedelta(days=30)) < timedelta(minutes=1)


# ---------------------------------------------------------------- needs the database

# Texts that are not a token, some of which PostgreSQL could not even hold.
NOT_TOKENS = ["", "no-such-token", "t\u00f6ken", "x" * 100_000, "a\x00b", "a\ud800b"]
NOT_TOKEN_IDS = ["empty", "unknown", "non-ascii", "very-long", "nul", "surrogate"]


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def sha256_hex(token):
    return hashlib.sha256(token.encode()).hexdigest()


def test_sign_up_gives_a_user(conn):
    user = sign_up(conn, "ada", PASSWORD)
    assert isinstance(user, User)
    assert user.name == "ada"
    assert isinstance(user.id, int)


def test_the_users_table_holds_no_plain_password(conn):
    sign_up(conn, "ada", PASSWORD)
    row = conn.execute("SELECT * FROM users").fetchone()
    assert PASSWORD not in repr(row)
    stored = conn.execute("SELECT password_hash FROM users").fetchone()[0]
    assert password_matches(PASSWORD, stored)


def test_a_taken_name_leaves_the_transaction_usable(conn):
    sign_up(conn, "ada", PASSWORD)
    with pytest.raises(Taken):
        sign_up(conn, "ada", "another password")
    assert count(conn, "users") == 1
    assert log_in(conn, "ada", PASSWORD) is not None


def test_two_sign_ups_at_the_same_moment_give_one_user_and_one_taken(pool):
    barrier = threading.Barrier(2, timeout=10)
    results = []

    def one_sign_up():
        with pool.connection() as conn:
            barrier.wait()
            try:
                results.append(sign_up(conn, "ada", PASSWORD))
            except Taken:
                results.append("taken")
            conn.commit()  # at once: the other INSERT may be waiting for it

    run_threads(one_sign_up, one_sign_up)

    assert results.count("taken") == 1
    assert [r.name for r in results if r != "taken"] == ["ada"]
    with pool.connection() as conn:
        assert count(conn, "users") == 1


def test_log_in_gives_a_token_that_who_knows(conn):
    user = sign_up(conn, "ada", PASSWORD)
    token = log_in(conn, "ada", PASSWORD)
    assert isinstance(token, str)
    assert len(token) >= 43  # 32 random bytes, URL-safe
    assert who(conn, token) == user


def test_log_in_with_a_wrong_password_or_unknown_name_is_none(conn):
    sign_up(conn, "ada", PASSWORD)
    assert log_in(conn, "ada", WRONG) is None
    assert log_in(conn, "bob", PASSWORD) is None
    assert count(conn, "tokens") == 0


def test_two_log_ins_give_two_tokens_that_both_work(conn):
    user = sign_up(conn, "ada", PASSWORD)
    first = log_in(conn, "ada", PASSWORD)
    second = log_in(conn, "ada", PASSWORD)
    assert first != second
    assert who(conn, first) == user
    assert who(conn, second) == user


def test_only_the_sha256_of_a_token_is_stored(conn):
    sign_up(conn, "ada", PASSWORD)
    token = log_in(conn, "ada", PASSWORD)
    rows = conn.execute("SELECT * FROM tokens").fetchall()
    assert len(rows) == 1
    assert token not in repr(rows)
    assert conn.execute("SELECT hash FROM tokens").fetchone()[0] == sha256_hex(token)


def test_a_token_expires_30_days_ahead(conn):
    sign_up(conn, "ada", PASSWORD)
    log_in(conn, "ada", PASSWORD)
    expires = conn.execute("SELECT expires FROM tokens").fetchone()[0]
    # This computer's clock set it; the container's clock can drift after sleep.
    ahead = expires - datetime.now(timezone.utc)
    assert abs(ahead - timedelta(days=30)) < timedelta(minutes=1)


def test_an_expired_token_is_nobody(conn):
    sign_up(conn, "ada", PASSWORD)
    token = log_in(conn, "ada", PASSWORD)
    conn.execute("UPDATE tokens SET expires = now() - interval '1 day'")
    assert who(conn, token) is None


@pytest.mark.parametrize("text", NOT_TOKENS, ids=NOT_TOKEN_IDS)
def test_who_with_text_that_is_no_token_is_none(conn, text):
    user = sign_up(conn, "ada", PASSWORD)
    token = log_in(conn, "ada", PASSWORD)
    assert who(conn, text) is None
    assert who(conn, token) == user  # the transaction still works


@pytest.mark.parametrize("text", NOT_TOKENS, ids=NOT_TOKEN_IDS)
def test_log_out_with_text_that_is_no_token_does_nothing(conn, text):
    user = sign_up(conn, "ada", PASSWORD)
    token = log_in(conn, "ada", PASSWORD)
    log_out(conn, text)
    assert who(conn, token) == user


def test_log_out_drops_that_token_only_and_twice_is_harmless(conn):
    user = sign_up(conn, "ada", PASSWORD)
    first = log_in(conn, "ada", PASSWORD)
    second = log_in(conn, "ada", PASSWORD)
    log_out(conn, first)
    log_out(conn, first)
    assert who(conn, first) is None
    assert who(conn, second) == user


def test_an_unknown_name_hashes_exactly_like_a_wrong_password(conn, monkeypatch):
    sign_up(conn, "ada", PASSWORD)
    calls = record_scrypt_calls(monkeypatch)

    assert log_in(conn, "ada", WRONG) is None
    assert calls == [(32768, 8, 3)]

    calls.clear()
    assert log_in(conn, "bob", WRONG) is None
    assert calls == [(32768, 8, 3)]


def test_an_unknown_name_takes_about_as_long_as_a_wrong_password(conn):
    sign_up(conn, "ada", PASSWORD)

    def seconds(name):
        start = time.perf_counter()
        assert log_in(conn, name, WRONG) is None
        return time.perf_counter() - start

    wrong, unknown = [], []
    for _ in range(5):
        wrong.append(seconds("ada"))
        unknown.append(seconds("bob"))
    assert 0.5 < statistics.median(unknown) / statistics.median(wrong) < 2


@pytest.mark.parametrize(
    "password",
    ["x' OR '1'='1", "'; DROP TABLE users; --", '"quoted" %s \\ password'],
)
def test_quotes_and_sql_in_a_password_are_just_data(conn, password):
    user = sign_up(conn, "ada", password)
    assert who(conn, log_in(conn, "ada", password)) == user
    assert log_in(conn, "ada", password + "'") is None
    assert count(conn, "users") == 1


def test_sign_up_does_not_commit(pool):
    with pool.connection() as conn:
        sign_up(conn, "ada", PASSWORD)
        conn.rollback()
    with pool.connection() as conn:
        assert count(conn, "users") == 0


def test_log_in_does_not_commit(pool):
    with pool.connection() as conn:
        sign_up(conn, "ada", PASSWORD)  # committed when the block ends
    with pool.connection() as conn:
        assert log_in(conn, "ada", PASSWORD) is not None
        conn.rollback()
    with pool.connection() as conn:
        assert count(conn, "tokens") == 0


def test_log_out_does_not_commit(pool):
    with pool.connection() as conn:
        user = sign_up(conn, "ada", PASSWORD)
        token = log_in(conn, "ada", PASSWORD)
    with pool.connection() as conn:
        log_out(conn, token)
        conn.rollback()
    with pool.connection() as conn:
        assert who(conn, token) == user
