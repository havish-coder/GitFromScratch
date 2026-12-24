"""Names, passwords and login tokens.

Invariant: neither a password nor a token is ever stored. A password is kept as a salted
scrypt hash (slow on purpose, so guessing is slow), a token as its SHA-256.
"""

import hashlib
import hmac
import ntpath
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone

from forge import db

NAME = r"[a-z0-9]([a-z0-9._-]{0,37}[a-z0-9])?"
RESERVED_USERS = {"api", "login", "logout", "new", "settings", "assets", "static"}
NAME_RULE = (
    "a name is 1 to 39 of a-z, 0-9, '.', '_' and '-', starts and ends with a letter or"
    " digit, has no '..', doesn't end in .git or .lock and isn't reserved by Windows"
)
USER_RULE = "a user name also has no '.' or '_' and isn't a word the server uses"

N, R, P = 2**15, 8, 3  # one hash takes 32 MiB of memory
_slots = threading.BoundedSemaphore(4)  # so many logins at once can't use up the memory
_NOBODY = f"scrypt${N}${R}${P}${'00' * 16}${'00' * 32}"  # checked for an unknown name


class BadName(Exception):
    """The text names the rule, never the input."""


class BadPassword(Exception):
    """The text names the rule, never the input."""


# --- rules ---------------------------------------------------------------------


def check_repo_name(name):
    if (
        not re.fullmatch(NAME, name)
        or ".." in name
        or name.endswith((".git", ".lock"))
        or ntpath.isreserved(name)  # con, nul.txt, ...
    ):
        raise BadName(NAME_RULE)


def check_user_name(name):
    check_repo_name(name)
    if "." in name or "_" in name or name in RESERVED_USERS:
        raise BadName(f"{NAME_RULE}; {USER_RULE}")


def _check_password(password):
    # A lone surrogate can't be written as UTF-8.
    if not 8 <= len(password) <= 200 or re.search("[\ud800-\udfff]", password):
        raise BadPassword("a password is 8 to 200 characters of valid text")


# --- hashing -------------------------------------------------------------------


def _scrypt(password, salt, n, r, p):
    with _slots:
        return hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=64 * 1024 * 1024,
            dklen=32,
        )


def hash_password(password):
    """scrypt$n$r$p$salt$hash: all that is needed to check the password later."""
    salt = secrets.token_bytes(16)  # equal passwords get different hashes
    return f"scrypt${N}${R}${P}${salt.hex()}${_scrypt(password, salt, N, R, P).hex()}"


def password_matches(password, stored):
    """Hash again with the stored salt and parameters, and compare in constant time."""
    _, n, r, p, salt, digest = stored.split("$")
    found = _scrypt(password, bytes.fromhex(salt), int(n), int(r), int(p))
    return hmac.compare_digest(found, bytes.fromhex(digest))


def _token_hash(token):
    # surrogatepass: any text a client sends can be hashed; no real token matches junk.
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


# --- accounts ------------------------------------------------------------------


def sign_up(conn, name, password):
    """The new db.User. Hashes before the first query, so no transaction waits for it."""
    check_user_name(name)
    _check_password(password)
    stored = hash_password(password)
    return db.add_user(conn, name, stored)


def log_in(conn, name, password):
    """A new token, or None. An unknown name takes as long as a wrong password."""
    try:
        check_user_name(name)
        _check_password(password)
    except (BadName, BadPassword):
        return None  # no such user can exist, so being quick tells nothing
    found = db.find_user(conn, name)
    if found is None:
        password_matches(password, _NOBODY)
        return None
    user, stored = found
    if not password_matches(password, stored):
        return None
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=30)
    db.add_token(conn, user.id, _token_hash(token), expires)
    return token


def who(conn, token):
    """The db.User this token logs in, or None."""
    return db.user_by_token(conn, _token_hash(token))


def log_out(conn, token):
    db.drop_token(conn, _token_hash(token))
