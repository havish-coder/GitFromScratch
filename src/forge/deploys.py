"""Deployment as seen from a repo: which commit is next, and why it isn't deployed yet
(contract m8.md, section 4). The rules themselves are in deploys_db.
"""

from forge import deploy_file, deploys_db
from tgit import refs


def newest(folder):
    """The newest commit of main, or None."""
    return refs.branches(folder).get(refs.read_head(folder)[0])


def is_release(conn, repo_id, commit):
    return conn.execute(
        "SELECT 1 FROM releases WHERE repo_id = %s AND commit = %s", (repo_id, commit)
    ).fetchone() is not None


def candidate(conn, folder, repo_id, commit):
    """(made, why): what add_release needs for this commit, or why it can't be a release yet.

    The engine and the page ask the same question here, so they can't disagree.
    """
    if commit is None:
        return None, "there is no commit yet"
    try:
        made = deploy_file.find(folder, commit)
    except deploy_file.BadDeployFile as bad:
        made = bad
    if made is None:
        return None, "this commit has no .tinyforge/deploy.yml"
    return made, deploys_db.why_not(conn, repo_id, commit)
