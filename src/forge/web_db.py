"""The questions only the web pages ask the database.

Invariant: as in db.py, a function takes an open connection and never commits.
"""


def repos_of(conn, user_id):
    """[(owner, name, role)] of every repo the user has a role on, their own ones first.

    One row per repo: the join takes only this user's collaborator row, and (repo, user)
    is unique there. The owner is admin, as in db.role.
    """
    return conn.execute(
        "SELECT users.name, repos.name,"
        "  CASE WHEN repos.owner_id = %(user)s THEN 'admin' ELSE collaborators.role END"
        " FROM repos JOIN users ON users.id = repos.owner_id"
        " LEFT JOIN collaborators"
        "   ON collaborators.repo_id = repos.id AND collaborators.user_id = %(user)s"
        " WHERE repos.owner_id = %(user)s OR collaborators.user_id = %(user)s"
        " ORDER BY repos.owner_id <> %(user)s,"  # false sorts first: own ones
        '   users.name COLLATE "C", repos.name COLLATE "C"',
        {"user": user_id},
    ).fetchall()


def people_of(conn, repo_id):
    """[(user, role)] of the collaborators, by name. The owner has no row there."""
    return conn.execute(
        "SELECT users.name, collaborators.role"
        " FROM collaborators JOIN users ON users.id = collaborators.user_id"
        " WHERE collaborators.repo_id = %s"
        ' ORDER BY users.name COLLATE "C"',
        (repo_id,),
    ).fetchall()
