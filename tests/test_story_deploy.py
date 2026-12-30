"""The whole story of docs/BRIEF.md 1.5, on the demo project of examples/prices.

Three people with the real `tgit`, a real server with its pages, the engine, and the real runner
and deployer with real containers. Only the clock is helped: a round of the engine is made by
hand, and the night comes when the test says so.

With the image `tinyforge/job` on this computer the demo runs as it is. Without it a plain Python
image does: a small scikit-learn is then part of the repo, and CI calls the tests without pytest.
"""

import http.client
import json
import random
import re
import uuid

import pytest

from deploy_helpers import clean_deployers
from run_helpers import change, checks, clean_runners, rows, tx
from test_deployer_docker import base as plain_image  # noqa: F401  (a fixture)
from test_deployer_docker import docker, free_port
from test_example_prices import PRICES, ROOT
from test_story import Person
from test_web_account import assert_redirect, post
from test_web_pages import ask, words

pytest_plugins = ["forge_fixtures"]

SHOP, PAGE = "/ada/shop", "/ada/shop/deployments"
FULL = "tinyforge/job"
SERVE, DEPLOY, TEST = "prices/serve.py", ".tinyforge/deploy.yml", "tests/test_serve.py"
EXAMPLE = "/predict?area=90&rooms=3&age=20&distance=5"
CALL_TESTS = """import glob, runpy
for path in sorted(glob.glob("tests/test_story_*.py")):
    for name, test in runpy.run_path(path).items():
        if name.startswith("test_"):
            test()
            print("passed:", path, name)
"""
# What the three stories change. A and B want the same line, C another one of the same file.
LINE = "Running in {stage}, version {commit}.\\nTry /predict?{example}"
LINE_A = "Running in {stage}, version {commit}.\\nAsk for a price: /predict?{example}"
LINE_B = "This is {stage}, version {commit}.\\nTry /predict?{example}"
LINE_AB = "This is {stage}, version {commit}.\\nAsk for a price: /predict?{example}"
PRICE, PRICE_C = "round(predict(model, house))", "round(predict(model, house), -2)"
PRICE_E = "round(RATE * predict(model, house), -2)"


def own_test(words):
    return ("from prices.serve import first_page\n\n\n"
            f'def test_the_first_page():\n    assert "{words}" in first_page()\n')


def demo(image):
    """{path: text} of the demo project, for the image that is here."""
    found = {path.relative_to(PRICES).as_posix(): path.read_text("utf-8")
             for path in PRICES.rglob("*")
             if path.is_file() and not re.search("__pycache__|_cache", str(path))}
    if image == FULL:
        return found
    stand_in = ROOT / "tests" / "stand_in"
    found |= {path.relative_to(stand_in).as_posix(): path.read_text("utf-8")
              for path in stand_in.rglob("*.py")}
    found["call_tests.py"] = CALL_TESTS
    for path in found:
        if path.startswith(".tinyforge/"):
            text = found[path].replace(FULL, image)
            text = re.sub(r"run: pytest.*", "run: PYTHONPATH=. python call_tests.py", text)
            found[path] = re.sub(r"run: ruff.*", "run: python -m compileall -q prices", text)
    return found


class Developer(Person):
    def file(self, path):
        return (self.work / path).read_bytes().decode()

    def save(self, message, **changed):
        """Write the files, add and commit them. The commit."""
        for path, text in changed.items():
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_bytes(text.encode())
        self.tgit("add", *changed)
        self.tgit("commit", "-m", message)
        return self.rev("HEAD")

    def edit(self, message, *edits, **added):
        """Commit with `old` replaced by `new` for each (path, old, new)."""
        for path, old, new in edits:
            text = added.get(path) or self.file(path)
            assert text.count(old) == 1, (path, old)
            added[path] = text.replace(old, new)
        return self.save(message, **added)


class World:
    """The server, the engine, one runner and one deployer."""

    def __init__(self, site, image, gateway):
        from deployer.client import Client as DeployerClient
        from forge import auth, deploys_db, jobs_db
        from forge.engine import Engine
        from runner.client import Client

        self.server, self.pool = site, site.pool
        self.image, self.gateway = image, gateway
        self.name = f"pytest-{uuid.uuid4().hex}"
        self.engine, self.clean = Engine(site.pool, site.storage), False
        url = f"http://127.0.0.1:{site.port}"
        tx(self.pool, jobs_db.add_runner, self.name, auth._token_hash("a-runner"))
        tx(self.pool, deploys_db.add_deployer, self.name, auth._token_hash("a-deployer"))
        self.runner, self.deployer = Client(url, "a-runner"), DeployerClient(url, "a-deployer")

    def run_job(self):
        from runner import box, work

        job = self.runner.take()
        if job:
            work.do(self.runner, job, lambda job, files: box.Box(self.name, job, files))
        return job

    def deploy(self):
        """One task, as the program does it."""
        from deployer import __main__ as program
        from deployer import right

        if not self.clean:
            assert right.put_right(self.name, self.deployer.state(), self.gateway) == []
        task = self.deployer.take()
        self.clean = task is None or program.one_task(
            self.deployer, task, self.name, [self.image], self.gateway)
        return task

    def settle(self):
        """Rounds and work until there is nothing left to do."""
        for _ in range(100):
            self.engine.round()
            if not any([self.run_job(), self.deploy()]):
                return
        raise AssertionError("it never ends")

    def remove(self):
        for label in ("tinyforge.deployer", "tinyforge.runner"):
            mine = f"label={label}={self.name}"
            for ls, rm in [(("ps", "-aq"), ("rm", "-f")),
                           (("network", "ls", "-q"), ("network", "rm")),
                           (("image", "ls", "-q"), ("image", "rm", "-f"))]:
                if found := set(docker(*ls, "--filter", mine).split()):
                    docker(*rm, *found)


@pytest.fixture
def world(site, plain_image, monkeypatch):  # noqa: F811
    from forge import deploys_db

    clean_deployers(site.pool)
    clean_runners(site.pool)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,127.0.0.2,localhost")
    # Names in Docker and ports hang on the repo. These can't be those of somebody's real one.
    change(site.pool, f"ALTER TABLE repos ALTER id RESTART WITH {random.randrange(10**8, 10**9)}")
    ports = {stage: free_port() for stage in ("dev", "qa", "uat", "prod")}
    monkeypatch.setattr(deploys_db, "port", lambda slot, stage: ports.get(stage))
    full = docker("image", "inspect", "--format", "{{.Id}}", FULL, check=False)
    one = World(site, FULL if full else plain_image, plain_image)
    one.ports = ports
    yield one
    one.remove()


class Story:
    """What the people do with the site."""

    def __init__(self, world, people):
        self.world, self.people = world, people
        for person in people:
            person.sign_up()
            person.login()
        self.tokens = {person.name: person.token() for person in people}

    def ask(self, who, method, path, json=None, status=200):
        return who.api(method, "/api/repos" + SHOP + path, json, self.tokens[who.name], status).json

    def propose(self, who, branch, title):
        """Push the branch, open a pull request and wait for CI. (its number, what it shows)"""
        who.tgit("push", "-u", "origin", branch)
        number = self.ask(who, "POST", "/pulls",
                          {"source": branch, "title": title, "body": ""}, 201)["number"]
        self.world.settle()
        return number, self.ask(who, "GET", f"/pulls/{number}")

    def merge(self, who, reviewer, number, head):
        """Approve and merge it; then everything runs that follows from it. The merge commit."""
        self.ask(reviewer, "POST", f"/pulls/{number}/reviews",
                 {"commit": head, "verdict": "approve", "body": ""}, 201)
        merged = self.ask(who, "POST", f"/pulls/{number}/merge", {"head": head})["commit"]
        self.world.settle()
        assert checks(self.world.pool, merged)["ci / test"] == "success"
        return merged

    def change_main(self, who, reviewer, branch, title, *edits, **added):
        """A pull request from the newest main that nobody objects to."""
        who.tgit("switch", "main")
        who.tgit("pull")
        who.tgit("switch", "-c", branch)
        head = who.edit(title, *edits, **added)
        number, shown = self.propose(who, branch, title)
        assert (shown["merge"], shown["blocked"]) == ("clean", ["approvals"])  # CI is green
        return self.merge(who, reviewer, number, head)

    # --- the page "Deployments" ----------------------------------------------------------

    def page(self, who, path=PAGE):
        reply = ask(self.world.server, path, self.tokens[who.name])
        assert reply.status == 200
        return words(reply)

    def press(self, who, path, **fields):
        reply = post(self.world.server, path, fields, self.tokens[who.name])
        if reply.status == 303:
            assert_redirect(reply, PAGE)
            self.world.settle()
        return reply.status

    def newest(self, stage):
        return rows(self.world.pool, "SELECT * FROM deployments WHERE stage = %s"
                    " ORDER BY id DESC LIMIT 1", stage)[0]

    def approve(self, who):
        waiting = self.newest("prod")
        assert waiting["state"] == "waiting"
        return self.press(who, f"{PAGE}/{waiting['id']}/approve")

    # --- the visitors --------------------------------------------------------------------

    def visit(self, stage, path="/"):
        connection = http.client.HTTPConnection("127.0.0.2", self.world.ports[stage], timeout=15)
        try:
            connection.request("GET", path)
            reply = connection.getresponse()
            assert reply.status == 200
            return reply.read().decode()
        finally:
            connection.close()

    def price(self, stage):
        return json.loads(self.visit(stage, EXAMPLE))["price"]

    def runs_in(self, **wanted):
        """The visitors of each environment get the version of this commit."""
        for stage, commit in wanted.items():
            assert f"{stage}, version {commit[:7]}" in self.visit(stage), stage


def test_the_whole_story(world, tmp_path):
    ada, bob, cyd = people = [Developer(tmp_path, name, world.server)
                              for name in ("ada", "bob", "cyd")]
    story = Story(world, people)
    ada.api("POST", "/api/repos", {"name": "shop"}, story.tokens["ada"], 201)
    for name in ("bob", "cyd"):
        story.ask(ada, "PUT", f"/collaborators/{name}", {"role": "write"}, 204)
    ada.clone()
    ada.save("Start", **demo(world.image))
    ada.tgit("push", "-u", "origin", "main")
    story.ask(ada, "PUT", "/protection", {"protection": {
        "approvals": 1, "checks": ["ci / test"], "up_to_date": False}}, 204)
    bob.clone(), cyd.clone()  # both from the old main

    # Story A. The first try has a mistake: CI is red, and that blocks the merge.
    ada.tgit("switch", "-c", "story-a")
    ada.save("Story A", **{"tests/test_story_a.py": own_test("Ask for a price")})
    number, shown = story.propose(ada, "story-a", "Story A")
    assert set(shown["blocked"]) == {"approvals", "checks"}
    head = ada.edit("Now with the code", (SERVE, LINE, LINE_A))
    ada.tgit("push")
    world.settle()
    assert story.ask(ada, "GET", f"/pulls/{number}")["blocked"] == ["approvals"]
    first = story.merge(ada, bob, number, head)

    # From now on main is deployed. The first release goes up to uat and waits there.
    assert story.press(ada, PAGE + "/settings", on="on") == 303
    story.runs_in(dev=first, qa=first, uat=first)
    assert "Development: anything may break" in story.visit("dev")
    with pytest.raises(OSError):
        story.visit("prod")
    assert "Release 1 waits for an approval" in story.page(bob)
    assert story.approve(bob) == 403  # a writer
    assert story.approve(ada) == 303
    story.runs_in(prod=first)
    assert "Welcome!" in story.visit("prod")
    images = rows(world.pool, "SELECT DISTINCT image_id FROM releases")
    assert len(images) == 1 and images[0]["image_id"].startswith("sha256:")

    # Story B: the same line, from the old main. A conflict, which bob solves by hand.
    bob.tgit("switch", "-c", "story-b")
    bob.edit("Story B", (SERVE, LINE, LINE_B), **{"tests/test_story_b.py": own_test("This is")})
    number, shown = story.propose(bob, "story-b", "Story B")
    assert (shown["merge"], shown["conflicts"]) == ("conflicts", [SERVE])
    refused = story.ask(bob, "POST", f"/pulls/{number}/merge", {"head": shown["head"]}, 409)
    assert refused["reason"] == "conflicts"
    bob.tgit("fetch")
    bob.tgit("merge", "origin/main", code=1)
    text, marked = re.subn("<<<<<<<.*?>>>>>>>[^\n]*\n",
                           lambda _: f'    return f"{{greeting}}\\n\\n{LINE_AB}\\n"\n',
                           bob.file(SERVE), flags=re.DOTALL)
    assert marked == 1
    head = bob.save("Merge main into story-b", **{SERVE: text})
    bob.tgit("push")
    world.settle()
    second = story.merge(bob, cyd, number, head)
    story.runs_in(dev=second, qa=second, uat=second, prod=first)

    # Story C: another line of the same file, also from the old main. No conflict.
    cyd.tgit("switch", "-c", "story-c")
    head = cyd.edit("Story C", (SERVE, PRICE, PRICE_C),
                    (TEST, "round(predict(model, EXAMPLE))", "round(predict(model, EXAMPLE), -2)"))
    number, shown = story.propose(cyd, "story-c", "Story C")
    assert shown["merge"] == "clean" and shown["behind"] > 0
    third = story.merge(cyd, ada, number, head)
    # Release 3 took the place of release 2, which nobody had approved.
    assert [d["state"] for d in rows(
        world.pool, "SELECT state FROM deployments WHERE stage = 'prod' ORDER BY id")] == [
        "success", "cancelled", "waiting"]
    assert story.approve(ada) == 303
    story.runs_in(dev=third, qa=third, uat=third, prod=third)
    good = story.price("prod")
    assert good % 100 == 0 and 250_000 < good < 350_000

    # A broken version: CI can't see it, because it never starts the server. It stops in dev.
    story.change_main(bob, ada, "tidy-up", "Tidy up", (DEPLOY, "prices.serve", "prices.server"))
    broken = story.newest("dev")
    assert (broken["state"], broken["reason"]) == ("failure", "the app stopped right away")
    assert "No module named prices.server" in story.page(cyd, f"{PAGE}/{broken['id']}")
    story.runs_in(dev=third, qa=third, uat=third, prod=third)
    assert len(rows(world.pool, "SELECT 1 FROM deployments WHERE release_id = %s",
                    broken["release_id"])) == 2  # the build and dev

    # One that breaks only in prod: the image is the same everywhere, the settings aren't.
    fifth = story.change_main(
        cyd, ada, "rate", "Prices in another currency",
        (DEPLOY, "prices.server", "prices.serve"),
        (DEPLOY, "  prod:\n", '  prod:\n    RATE: "1,10"\n'),
        (SERVE, "\n\ndef price_of", '\nRATE = float(os.environ.get("RATE", 1))\n\n\ndef price_of'),
        (SERVE, PRICE_C, PRICE_E))
    story.runs_in(dev=fifth, qa=fifth, uat=fifth, prod=third)
    assert story.approve(ada) == 303
    broken = story.newest("prod")
    assert (broken["state"], broken["reason"]) == ("failure", "the app stopped right away")
    assert "could not convert string to float" in story.page(ada, f"{PAGE}/{broken['id']}")
    story.runs_in(prod=third)
    assert story.price("prod") == good

    # The repair passes every check and is still wrong. Only people notice, and ada goes back.
    sixth = story.change_main(cyd, ada, "rate-again", "Repair the rate",
                              (DEPLOY, '"1,10"', '"110"'))
    assert story.approve(ada) == 303
    story.runs_in(prod=sixth)
    assert story.price("prod") > 50 * good and story.price("uat") == good
    back = f"{SHOP}/environments/prod/rollback"
    assert story.press(bob, back, release="3") == 403
    assert story.press(ada, back, release="3") == 303
    story.runs_in(dev=sixth, qa=sixth, uat=sixth, prod=third)
    assert story.price("prod") == good
    assert "rolled back by ada" in story.page(bob)
    assert story.ask(ada, "GET", "/refs")["branches"]["main"] == sixth  # no history was changed

    # The night: the model is trained again and the data checked, without anybody.
    assert change(world.pool, "UPDATE schedules SET next = now() - interval '1 minute'") == 1
    world.settle()
    [night] = rows(world.pool, "SELECT id, commit FROM runs WHERE trigger = 'schedule'")
    assert night["commit"] == sixth
    assert [job["state"] for job in rows(
        world.pool, "SELECT state FROM jobs WHERE run_id = %s", night["id"])] == ["success"] * 2

    # Of six releases and two failures nothing is left over but what runs.
    left = docker("ps", "-a", "--filter", f"label=tinyforge.deployer={world.name}",
                  "--format", "{{.Names}}").split()
    assert sorted(name.split("-")[1] for name in left) == ["app"] * 4 + ["gateway"] * 4

    # The timeline, by tgit, by real Git and on the site.
    ada.tgit("switch", "main")
    ada.tgit("pull")
    drawn = ada.tgit("log", "--graph", "--oneline")[0]
    assert drawn.count(b"Merge pull request #") == 6 and b"|\\" in drawn
    assert ada.git("fsck", "--strict") == b""
    titles = ada.git("log", "--first-parent", "--format=%s", "main").decode().splitlines()
    branches = ["story-a", "story-b", "story-c", "tidy-up", "rate", "rate-again"]
    assert titles[::-1] == ["Start", *(f"Merge pull request #{number} from {branch}"
                                       for number, branch in enumerate(branches, 1))]
    history = story.page(bob, SHOP + "/history")
    assert all(title in history for title in titles)
