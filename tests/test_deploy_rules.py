"""The rules of deployment (docs/contracts/m8.md, section 4)."""

import pytest

from deploy_helpers import CONFIG, STAGES, Shop, commit_of, image_of, rules
from run_helpers import change, rows, together, tx

pytest_plugins = ["forge_fixtures"]


@pytest.fixture
def shop(pool, password_hash):
    return Shop(pool, password_hash)


@pytest.fixture
def automatic(pool, password_hash):
    return Shop(pool, password_hash, automatic=True)


def rejected(reason, function, *args):
    from forge.storage import Rejected

    with pytest.raises(Rejected) as error:
        function(*args)
    assert error.value.reason == reason


def lost(function, *args):
    with pytest.raises(rules().Lost):
        function(*args)


# --- turning it on ---------------------------------------------------------------


def slots(shop):
    return {row["repo_id"]: row["slot"] for row in rows(shop.pool, "SELECT * FROM targets")}


def test_each_repo_gets_the_first_free_slot_and_keeps_it(shop):
    other = shop.add_repo("other")
    shop.do("turn", shop.repo, False, False)
    shop.do("turn", other, False, True)
    third = shop.add_repo("third")
    shop.do("turn", shop.repo, True, True)
    assert slots(shop) == {shop.repo: 0, other: 1, third: 2}


def test_there_is_room_for_ten(shop):
    for n in range(9):
        shop.add_repo(f"r{n}")
    rejected("no room", shop.add_repo, "r9")
    shop.do("turn", shop.repo, True, True)  # one that has a slot isn't asked


def test_repos_turned_on_at_the_same_moment_get_their_own_slots(shop):
    from forge import db

    repos = [tx(shop.pool, db.add_repo, shop.user, f"r{n}").id for n in range(8)]
    results = together(*(lambda r=repo: shop.do("turn", r, True, False) for repo in repos))
    assert results == [None] * 8
    assert sorted(slots(shop).values()) == list(range(9))


def test_turning_off_cancels_what_waits_and_not_what_runs(shop):
    shop.release(1)
    shop.run_all()
    shop.release(2)
    running = shop.take()
    shop.do("turn", shop.repo, False, False)
    waiting = shop.find("prod")
    assert (waiting["state"], waiting["reason"]) == ("cancelled", "deployment was turned off")
    shop.finish(running)
    dev = shop.find("dev", number=2)
    assert (dev["state"], dev["reason"]) == ("cancelled", "deployment was turned off")
    assert shop.take() is None
    shop.do("turn", shop.repo, True, False)
    shop.do("again", shop.repo, dev["id"], shop.user)
    assert shop.run_all() == ["2 dev", "2 qa", "2 uat"]


def test_what_is_off_is_not_handed_out(shop):
    shop.release(1)
    change(shop.pool, "UPDATE targets SET is_on = false")
    assert shop.take() is None
    assert shop.release(2) is None


# --- releases ----------------------------------------------------------------------


def test_a_release_is_numbered_and_its_build_queued(shop):
    assert shop.release(1) and shop.release(2)
    found = rows(shop.pool, "SELECT * FROM releases ORDER BY number")
    assert [(r["number"], r["commit"], r["config"], r["error"], r["image_id"]) for r in found] == [
        (1, commit_of(1), CONFIG, None, None), (2, commit_of(2), CONFIG, None, None)]
    assert shop.now() == ["1 build cancelled", "2 build queued"]
    assert shop.find("build", number=1)["reason"] == "replaced by release 2"


def test_a_commit_becomes_a_release_once(shop):
    assert shop.release(1)
    assert shop.release(1) is None
    assert shop.now() == ["1 build queued"]


def test_the_same_commit_at_the_same_moment(shop):
    made = together(*[lambda: shop.release(1)] * 6)
    assert sum(isinstance(found, int) for found in made) == 1 and made.count(None) == 5


def test_a_bad_file_is_a_release_without_deployments(shop):
    from forge.deploy_file import BadDeployFile

    shop.release(1)
    assert shop.do("add_release", shop.repo, commit_of(2), BadDeployFile("port: bad"))
    [_, bad] = rows(shop.pool, "SELECT config, error FROM releases ORDER BY number")
    assert bad == {"config": None, "error": "port: bad"}
    assert shop.now() == ["1 build queued"]


# --- from stage to stage --------------------------------------------------------------


def test_the_way_to_prod_with_an_approval(shop):
    shop.release(1)
    assert shop.run_all() == ["1 build", "1 dev", "1 qa", "1 uat"]
    waiting = shop.find("prod")
    assert waiting["state"] == "waiting" and waiting["user_id"] is None
    assert shop.live("uat") == 1 and shop.live("prod") is None
    shop.do("approve", shop.repo, waiting["id"], shop.user)
    assert shop.find("prod")["user_id"] == shop.user
    assert shop.run_all() == ["1 prod"]
    assert shop.live("prod") == 1


def test_the_way_to_prod_without_one(automatic):
    automatic.release(1)
    assert automatic.run_all() == [f"1 {stage}" for stage in STAGES]


def test_the_task_says_what_to_do(shop):
    other = shop.add_repo("other")
    shop.release(1, other)
    build = shop.take()
    assert (build.repo_id, build.stage, build.commit, build.config, build.image_id, build.port) == (
        other, "build", commit_of(1), CONFIG, None, None)
    shop.finish(build)
    seen = []
    while taken := shop.take():
        assert taken.image_id == image_of(1)
        seen.append((taken.stage, taken.port))
        shop.finish(taken)
    assert seen == [("dev", 8011), ("qa", 8012), ("uat", 8013)]


@pytest.mark.parametrize("stage", STAGES)
def test_after_a_failure_nothing_follows(automatic, stage):
    automatic.release(1)
    for _ in range(STAGES.index(stage)):
        automatic.run()
    taken = automatic.take()
    automatic.finish(taken, "failure", "it broke")
    assert automatic.take() is None
    last = automatic.all()[-1]
    assert (last["stage"], last["state"], last["reason"]) == (stage, "failure", "it broke")
    assert last["ended"] is not None
    assert stage == "build" or automatic.live(stage) is None


def test_a_failure_keeps_what_was_there(shop):
    shop.deploy(1)
    shop.release(2)
    shop.run()
    shop.run("failure")
    assert shop.live("dev") == 1


def test_a_newer_release_replaces_what_waits(shop):
    shop.deploy(1)
    shop.release(2)
    shop.run_all()
    shop.release(3)
    shop.run_all()
    old, new = shop.find("prod", number=2), shop.find("prod", number=3)
    assert (old["state"], old["reason"]) == ("cancelled", "replaced by release 3")
    assert new["state"] == "waiting"


def test_an_older_release_does_not_follow_a_newer_one(shop):
    """2 overtakes 1 while 1 is running in dev."""
    shop.release(1)
    shop.run()
    slow = shop.take()
    shop.release(2)
    assert shop.run() == "2 build"
    assert shop.find("dev", "queued")["number"] == 2
    assert shop.take() is None  # dev is taken by 1
    shop.finish(slow)
    assert shop.find("qa")["number"] == 1  # nothing newer was in qa yet
    assert shop.run_all()[-1] == "2 uat"
    assert shop.live("dev") == shop.live("qa") == 2


@pytest.mark.parametrize("state", ["waiting", "queued", "running", "success"])
def test_a_late_success_adds_nothing_where_a_newer_one_was(shop, state):
    shop.release(1)
    for _ in range(3):
        shop.run()
    slow = shop.take()  # 1 in uat
    shop.release(2)
    new = rows(shop.pool, "SELECT id FROM releases WHERE number = 2")[0]["id"]
    change(shop.pool, "INSERT INTO deployments (repo_id, release_id, stage, kind, state, key_hash,"
           " alive, ended) VALUES (%s, %s, 'prod', 'next', %s, 'k', now(), %s)",
           shop.repo, new, state, "now" if state == "success" else None)
    shop.finish(slow)
    assert shop.find("prod", number=1) is None


@pytest.mark.parametrize("state", ["failure", "cancelled"])
def test_a_newer_one_that_never_ran_there_does_not_count(shop, state):
    shop.release(1)
    for _ in range(3):
        shop.run()
    slow = shop.take()
    shop.release(2)
    new = rows(shop.pool, "SELECT id FROM releases WHERE number = 2")[0]["id"]
    change(shop.pool, "INSERT INTO deployments (repo_id, release_id, stage, kind, state, ended)"
           " VALUES (%s, %s, 'prod', 'next', %s, now())", shop.repo, new, state)
    shop.finish(slow)
    assert shop.find("prod", number=1)["state"] == "waiting"


# --- a deployment's life ----------------------------------------------------------------


def test_every_hand_out_has_a_new_key(shop):
    shop.release(1)
    first = shop.take()
    assert shop.take() is None
    shop.age(first, 61)
    assert shop.do("silent") == 1
    second = shop.take()
    assert second.id == first.id and second.key != first.key
    lost(shop.finish, first)
    lost(shop.do, "alive", first.id, first.key, b"")
    shop.finish(second)
    assert shop.find("dev")["state"] == "queued"


def test_finishing_twice_is_fine_and_changes_nothing(shop):
    shop.release(1)
    taken = shop.take()
    shop.finish(taken)
    before = shop.all()
    shop.finish(taken, image=image_of(9))
    assert shop.all() == before
    assert rows(shop.pool, "SELECT image_id FROM releases")[0]["image_id"] == image_of(1)
    lost(shop.finish, taken, "failure")


def test_only_a_successful_build_brings_an_image(shop):
    shop.release(1)
    build = shop.take()
    with pytest.raises(ValueError):
        shop.do("finish", build.id, build.key, "success", None, None)
    with pytest.raises(ValueError):
        shop.do("finish", build.id, build.key, "failure", None, image_of(1))
    shop.finish(build)
    dev = shop.take()
    with pytest.raises(ValueError):
        shop.do("finish", dev.id, dev.key, "success", None, image_of(1))


def test_the_log_is_replaced_and_may_hold_any_byte(shop):
    shop.release(1)
    taken = shop.take()
    shop.do("alive", taken.id, taken.key, b"one")
    shop.do("alive", taken.id, taken.key, bytes(range(256)))
    assert shop.find("build")["log"] == bytes(range(256))
    shop.age(taken, 61)
    shop.do("silent")
    shop.take()
    assert shop.find("build")["log"] == b""


def test_a_sign_of_life_counts_as_heard(shop):
    shop.release(1)
    taken = shop.take()
    shop.age(taken, 59)
    assert shop.do("silent") == 0
    shop.do("alive", taken.id, taken.key, b"")
    shop.age(taken, 59)
    assert shop.do("silent") == 0


def test_time_is_counted_without_gaps_and_limited(shop):
    shop.release(1)
    taken = shop.take()
    shop.age(taken, 50)
    shop.do("alive", taken.id, taken.key, b"")
    assert shop.find("build")["used"].total_seconds() == 15
    change(shop.pool, "UPDATE deployments SET used = '14 minutes 59 seconds'")
    shop.do("alive", taken.id, taken.key, b"")
    change(shop.pool, "UPDATE deployments SET used = '15 minutes 1 second'")
    # as the server does it: the end is committed, and then the deployer is told
    from forge.deploys_db import Lost

    with shop.pool.connection() as conn:
        with pytest.raises(Lost):
            rules().alive(conn, taken.id, taken.key, b"")
    build = shop.find("build")
    assert (build["state"], build["reason"]) == ("failure", "took more than 15 minutes")


def test_a_silent_one_is_tried_three_times(shop):
    shop.release(1)
    for state in ("queued", "queued", "failure"):
        taken = shop.take()
        shop.age(taken, 61)
        assert shop.do("silent") == 1
        assert shop.find("build")["state"] == state
    assert shop.find("build")["reason"] == "the deployer went silent 3 times"
    assert shop.do("silent") == 0


def test_a_silent_one_makes_room_for_one_that_is_queued(shop):
    shop.release(1)
    taken = shop.take()
    shop.release(2)
    shop.age(taken, 61)
    shop.do("silent")
    assert shop.now() == ["1 build cancelled", "2 build queued"]


def test_a_silent_one_is_cancelled_if_it_is_off(shop):
    shop.release(1)
    taken = shop.take()
    shop.do("turn", shop.repo, False, False)
    shop.age(taken, 61)
    shop.do("silent")
    assert shop.find("build")["reason"] == "deployment was turned off"


def test_after_a_gap_everybody_is_forgiven(shop):
    shop.release(1)
    shop.age(shop.take(), 3600)
    shop.do("forgive")
    assert shop.do("silent") == 0


# --- approve and reject -----------------------------------------------------------------


@pytest.fixture
def waiting(shop):
    """A shop with release 1 in prod and release 2 waiting for it."""
    shop.deploy(1)
    shop.release(2)
    shop.run_all()
    return shop, shop.find("prod", "waiting")["id"]


def test_reject(waiting):
    shop, number = waiting
    shop.do("reject", shop.repo, number, shop.user)
    found = shop.find("prod")
    assert (found["state"], found["reason"], found["user_id"]) == (
        "cancelled", "rejected by ada", shop.user)
    rejected("not waiting", shop.do, "approve", shop.repo, number, shop.user)
    rejected("not waiting", shop.do, "reject", shop.repo, number, shop.user)
    assert shop.take() is None and shop.live("prod") == 1


def test_only_what_waits_is_approved(waiting):
    shop, number = waiting
    shop.release(3)
    shop.run_all()
    rejected("not waiting", shop.do, "approve", shop.repo, number, shop.user)  # replaced
    new = shop.find("prod", "waiting")["id"]
    shop.do("approve", shop.repo, new, shop.user)
    rejected("not waiting", shop.do, "approve", shop.repo, new, shop.user)
    assert shop.run_all() == ["3 prod"]


@pytest.mark.parametrize("action", ["approve", "reject", "again"])
def test_a_deployment_of_another_repo_is_not_there(waiting, action):
    shop, number = waiting
    other = shop.add_repo("other")
    with pytest.raises(rules().Missing):
        shop.do(action, other, number, shop.user)


def test_making_it_automatic_approves_nothing(waiting):
    shop, _ = waiting
    shop.do("turn", shop.repo, True, True)
    assert shop.find("prod")["state"] == "waiting" and shop.take() is None


def test_approve_against_reject_and_a_new_release(waiting):
    shop, number = waiting
    for _ in range(3):
        shop.release(3)
    shop.run()
    for _ in range(2):
        shop.run()
    last = shop.take()  # 3 in uat: finishing it replaces 2
    results = together(
        lambda: shop.do("approve", shop.repo, number, shop.user),
        lambda: shop.do("reject", shop.repo, number, shop.user),
        lambda: shop.finish(last))
    assert results[2] is None
    assert [r is None for r in results[:2]].count(True) <= 1
    states = [d["state"] for d in shop.all() if d["stage"] == "prod"]
    assert states == ["success", "cancelled", "waiting"]


# --- roll back ---------------------------------------------------------------------------


def test_roll_back(shop):
    shop.deploy(1, 2)
    shop.do("rollback", shop.repo, "prod", 1, shop.user)
    made = shop.find("prod")
    assert (made["kind"], made["state"], made["user_id"]) == ("rollback", "queued", shop.user)
    taken = shop.take()
    assert (taken.stage, taken.commit, taken.image_id) == ("prod", commit_of(1), image_of(1))
    shop.finish(taken)
    assert shop.live("prod") == 1 and shop.live("uat") == 2
    shop.do("rollback", shop.repo, "prod", 2, shop.user)  # and forward again
    assert shop.run_all() == ["2 prod"]


def test_nothing_follows_a_rollback(shop):
    shop.deploy(1, 2)
    shop.do("rollback", shop.repo, "dev", 1, shop.user)
    assert shop.run_all() == ["1 dev"]
    assert shop.find("qa")["number"] == 2


def test_nothing_follows_a_rollback_even_where_its_release_failed_next(shop):
    shop.deploy(1)
    shop.release(2)
    shop.run()
    shop.run()
    shop.run("failure")  # 2 in qa
    for number in (1, 2):
        shop.do("rollback", shop.repo, "dev", number, shop.user)
        assert shop.run_all() == [f"{number} dev"]


def test_roll_back_while_a_release_waits(waiting):
    shop, number = waiting
    shop.deploy()
    shop.do("approve", shop.repo, number, shop.user)
    shop.run_all()
    shop.release(3)
    shop.run_all()
    assert shop.find("prod", "waiting")["number"] == 3
    shop.do("rollback", shop.repo, "prod", 1, shop.user)
    rejected("busy", shop.do, "approve", shop.repo, shop.find("prod", "waiting")["id"], shop.user)
    assert shop.run_all() == ["1 prod"]
    assert shop.find("prod", "waiting")["number"] == 3
    shop.do("approve", shop.repo, shop.find("prod", "waiting")["id"], shop.user)
    assert shop.run_all() == ["3 prod"]


def test_a_release_that_arrives_to_wait_leaves_a_queued_rollback_alone(shop):
    shop.deploy(1, 2)
    shop.release(3)
    for _ in range(3):
        shop.run()
    uat = shop.take()
    shop.do("rollback", shop.repo, "prod", 1, shop.user)
    shop.finish(uat)
    assert shop.find("prod", "queued")["kind"] == "rollback"
    assert shop.find("prod", "waiting")["number"] == 3


def test_one_that_would_be_queued_gives_way_to_a_queued_rollback(automatic):
    automatic.deploy(1, 2)
    automatic.release(3)
    build = automatic.take()
    automatic.do("rollback", automatic.repo, "dev", 1, automatic.user)
    automatic.finish(build)
    made = automatic.find("dev", number=3)
    assert (made["state"], made["reason"]) == ("cancelled", "a rollback was asked for")
    assert automatic.run_all() == ["1 dev"]
    automatic.do("again", automatic.repo, made["id"], automatic.user)
    assert automatic.run_all() == ["3 dev", "3 qa", "3 uat", "3 prod"]


def test_one_that_would_be_queued_gives_way_to_a_running_rollback(automatic):
    automatic.deploy(1, 2)
    automatic.release(3)
    for _ in range(3):
        automatic.run()
    uat = automatic.take()
    automatic.do("rollback", automatic.repo, "prod", 1, automatic.user)
    back = automatic.take()
    automatic.finish(uat)
    made = automatic.find("prod", number=3)
    assert (made["state"], made["reason"]) == ("cancelled", "a rollback was asked for")
    automatic.finish(back)
    assert automatic.run_all() == [] and automatic.live("prod") == 1
    automatic.do("again", automatic.repo, made["id"], automatic.user)
    assert automatic.run_all() == ["3 prod"]


def test_a_release_that_arrives_to_wait_waits_beside_a_running_rollback(shop):
    shop.deploy(1, 2)
    shop.release(3)
    for _ in range(3):
        shop.run()
    uat = shop.take()
    shop.do("rollback", shop.repo, "prod", 1, shop.user)
    back = shop.take()
    shop.finish(uat)
    shop.finish(back)
    assert shop.find("prod", "waiting")["number"] == 3 and shop.live("prod") == 1


def test_after_the_rollback_the_next_release_goes_forward_again(automatic):
    automatic.deploy(1, 2)
    automatic.do("rollback", automatic.repo, "prod", 1, automatic.user)
    automatic.run_all()
    automatic.deploy(3)
    assert automatic.live("prod") == 3


def test_a_rollback_is_handed_out_before_older_work_of_other_repos(shop):
    shop.deploy(1, 2)
    others = [shop.add_repo(f"r{n}") for n in range(2)]
    for repo in others:
        shop.release(1, repo)
    shop.do("rollback", shop.repo, "prod", 1, shop.user)
    taken = [shop.take() for _ in range(3)]
    assert [t.repo_id for t in taken] == [shop.repo, *others]
    assert taken[0].stage == "prod"


def test_what_can_not_be_rolled_back_to(shop):
    shop.deploy(1, 2)
    shop.release(3)
    shop.run()
    shop.run("failure")  # 3 never ran in dev
    for number in (2, 3, 4, 0):  # 2 runs there now
        rejected("not possible", shop.do, "rollback", shop.repo, "dev", number, shop.user)
    with pytest.raises(rules().Missing):
        shop.do("rollback", shop.repo, "build", 1, shop.user)
    shop.do("rollback", shop.repo, "dev", 1, shop.user)
    rejected("busy", shop.do, "rollback", shop.repo, "dev", 1, shop.user)
    taken = shop.take()
    rejected("busy", shop.do, "rollback", shop.repo, "dev", 1, shop.user)
    shop.finish(taken)
    shop.do("turn", shop.repo, False, False)
    rejected("off", shop.do, "rollback", shop.repo, "dev", 2, shop.user)


def test_only_the_last_five_can_be_rolled_back_to(shop):
    shop.deploy(*range(1, 8))
    assert [r.number for r in shop.do("kept", shop.repo, "prod")] == [7, 6, 5, 4, 3]
    rejected("not possible", shop.do, "rollback", shop.repo, "prod", 2, shop.user)
    shop.do("rollback", shop.repo, "prod", 3, shop.user)
    shop.run_all()
    assert [r.number for r in shop.do("kept", shop.repo, "prod")] == [3, 7, 6, 5, 4]


def test_two_rollbacks_at_once(shop):
    shop.deploy(1, 2, 3)
    results = together(
        *(lambda n=n: shop.do("rollback", shop.repo, "prod", n, shop.user) for n in (1, 2, 1, 2)))
    assert [getattr(r, "reason", None) for r in results].count("busy") == 3


# --- try again ---------------------------------------------------------------------------


def test_try_again(shop):
    shop.release(1)
    shop.run()
    shop.run("failure")
    failed = shop.find("dev")
    shop.do("again", shop.repo, failed["id"], shop.user)
    made = shop.find("dev")
    assert (made["kind"], made["state"], made["user_id"]) == ("again", "queued", shop.user)
    rejected("not the last", shop.do, "again", shop.repo, failed["id"], shop.user)
    assert shop.run_all() == ["1 dev", "1 qa", "1 uat"]
    rejected("not possible", shop.do, "again", shop.repo, made["id"], shop.user)  # it succeeded


def test_try_again_in_prod_is_the_approval(waiting):
    shop, number = waiting
    shop.do("reject", shop.repo, number, shop.user)
    shop.do("again", shop.repo, number, shop.user)
    assert shop.run_all() == ["2 prod"]


def test_not_again_once_a_newer_one_was_there(shop):
    shop.release(1)
    shop.run()
    shop.run("failure")
    failed = shop.find("dev")["id"]
    shop.release(2)
    shop.run()
    rejected("newer release", shop.do, "again", shop.repo, failed, shop.user)
    shop.run_all()
    rejected("newer release", shop.do, "again", shop.repo, failed, shop.user)


def test_not_again_while_busy_or_off(shop):
    shop.release(1)
    shop.run()
    shop.run("failure")
    failed = shop.find("dev")["id"]
    shop.do("again", shop.repo, failed, shop.user)
    taken = shop.take()
    shop.finish(taken, "failure")
    last = shop.find("dev")["id"]
    results = together(*[lambda: shop.do("again", shop.repo, last, shop.user)] * 4)
    assert sum(isinstance(result, int) for result in results) == 1
    shop.do("turn", shop.repo, False, False)
    rejected("off", shop.do, "again", shop.repo, shop.find("dev")["id"], shop.user)


# --- which images are needed ---------------------------------------------------------------


def test_the_images_to_keep(shop):
    def keep():
        return {int(image[7:], 16) for image in shop.do("images", shop.repo)}

    assert keep() == set()
    shop.deploy(*range(1, 8))
    assert keep() == {3, 4, 5, 6, 7}
    shop.release(8)
    shop.run()
    assert 8 in keep()  # queued for dev
    shop.run("failure")
    assert 8 in keep()  # Try again needs it
    shop.release(9)
    shop.run()
    shop.run("failure")
    assert {8, 9} <= keep()
    shop.release(10)
    shop.run()
    shop.run()
    assert not {8, 9} & keep()  # a newer one ran where they failed


# --- races -------------------------------------------------------------------------------


def test_many_takers_get_each_task_once(shop):
    for n in range(5):
        shop.release(1, shop.add_repo(f"r{n}"))
    taken = []
    for _ in range(4):  # a repo that is locked just now is passed over and asked again
        taken += [t for t in together(*[shop.take] * 8) if t is not None]
    assert all(isinstance(t, rules().Taken) for t in taken)
    assert len({t.id for t in taken}) == len(taken) == 5


def test_two_deployments_never_run_in_one_place(shop):
    shop.release(1)
    first = shop.take()
    shop.release(2)
    assert together(*[shop.take] * 6) == [None] * 6
    shop.finish(first)
    assert shop.take() is not None
