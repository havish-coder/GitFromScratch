"""What the tests of the workflow engine share (docs/contracts/m7.md).

`forge` is imported inside the functions, so a missing module fails each test by itself.
"""

import threading

from psycopg.rows import dict_row

from pull_helpers import plain

CI = ".tinyforge/workflows/ci.yml"


def flow(*on, jobs=None, branches=None, crons=(), name=None):
    """The bytes of a workflow file. `jobs` is {name: [needs]}."""
    lines = [f"name: {name}"] if name else []
    lines.append("on:")
    for trigger in on:
        lines.append(f"  {trigger}:")
        if trigger == "push" and branches:
            lines.append("    branches: [%s]" % ", ".join(f'"{b}"' for b in branches))
    if crons:
        lines.append("  schedule:")
        lines += [f'    - cron: "{cron}"' for cron in crons]
    lines.append("jobs:")
    for job, needs in (jobs or {"test": []}).items():
        lines += [f"  {job}:", "    image: tinyforge/job"]
        if needs:
            lines.append(f"    needs: [{', '.join(needs)}]")
        lines += ["    steps:", "      - run: pytest -q"]
    return ("\n".join(lines) + "\n").encode()


def files(workflow=None, **extra):
    """The files of a commit that merges cleanly into the Team's base."""
    found = {"f": plain(), "g": b"g\n", **extra}
    if workflow is not None:
        found[CI] = workflow
    return found


def clean_runners(pool):
    """`runners` hangs on no user, so the TRUNCATE of `pool` doesn't reach it."""
    with pool.connection() as conn:
        conn.execute("SET LOCAL lock_timeout = '10s'")
        conn.execute("TRUNCATE runners CASCADE")


def tx(pool, function, *args, **kwargs):
    """function(conn, ...) in a transaction of its own, which fails instead of hanging."""
    with pool.connection() as conn:
        conn.execute("SET LOCAL lock_timeout = '10s'")
        return function(conn, *args, **kwargs)


def rows(pool, sql, *args):
    with pool.connection() as conn:
        return conn.cursor(row_factory=dict_row).execute(sql, args or None).fetchall()


def change(pool, sql, *args):
    """An UPDATE or DELETE, with which the tests move time."""
    with pool.connection() as conn:
        conn.execute("SET LOCAL lock_timeout = '10s'")
        return conn.execute(sql, args or None).rowcount


def runs(pool):
    return rows(pool, "SELECT * FROM runs ORDER BY id")


def jobs(pool, run_id=None):
    """{name: row}, of one run or (if the names differ) of all."""
    found = rows(pool, "SELECT * FROM jobs WHERE %s::bigint IS NULL OR run_id = %s ORDER BY id",
                 run_id, run_id)
    return {job["name"]: job for job in found}


def checks(pool, commit):
    """{name: newest state} of a commit."""
    found = rows(pool, "SELECT name, state FROM checks WHERE commit = %s ORDER BY id", commit)
    return {check["name"]: check["state"] for check in found}


def add_bare_runner(pool, name="box"):
    """A runner's row, for tests of the database that never use its token."""
    with pool.connection() as conn:
        return conn.execute(
            "INSERT INTO runners (name, token_hash) VALUES (%s, %s) RETURNING id",
            (name, f"no token of {name}"),
        ).fetchone()[0]


def together(*functions):
    """Run them in threads that start at the same moment; what each returned or raised."""
    start = threading.Barrier(len(functions))
    results = [None] * len(functions)

    def work(place, function):
        try:
            start.wait(10)
            results[place] = function()
        except BaseException as error:  # handed to the test
            results[place] = error

    threads = [threading.Thread(target=work, args=pair, daemon=True)
               for pair in enumerate(functions)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads), "a thread hangs"
    return results
