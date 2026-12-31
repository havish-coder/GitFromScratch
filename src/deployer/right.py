"""Make Docker agree with the server's records, never the other way round (m8.md, section 6).

It needs no memory of what happened before, so it is the answer to every crash.
"""

from time import monotonic, sleep

from deployer import docker
from deployer.docker import Failed
from deployer.place import LABEL, Place, containers, networks

START_WAIT = 30  # seconds for a restarted app to answer, before it is pointed at


def put_right(deployer, state, gateway_image):
    """Start, point and remove. Returns what couldn't be done, in words."""
    problems, needed, nets = [], set(), set()
    for one in state["live"]:
        place = Place(deployer, one, one["deployment"], gateway_image)
        needed |= {place.app, place.gateway}
        nets.add(place.network)
        try:
            restore(place)
        except Failed as error:  # the others don't have to wait for this one
            problems.append(f"{place.app}: {error}")

    def attempt(*args):
        try:
            docker.call(*args)
        except Failed as error:
            problems.append(f"{args[-1]}: {error}")

    for name in containers(deployer):  # these first: they hold networks and images
        if name not in needed:
            attempt("rm", "-f", name)
    for name in networks(deployer):
        if name not in nets:
            attempt("network", "rm", name)
    keep = set(state["keep"])
    for line in docker.lines("image", "ls", "--no-trunc", "--filter", f"label={LABEL}={deployer}",
                             "--format", "{{.ID}} {{.Repository}}:{{.Tag}}"):
        image, tag = line.split(" ", 1)
        if image in keep:
            continue
        # By its tag, so that a name somebody else gave it keeps it alive.
        if tag.startswith("tinyforge/app-"):
            attempt("image", "rm", tag)
        elif tag.startswith("<none>"):
            attempt("image", "rm", image)
    return problems


def restore(place):
    place.prepare()
    if containers(place.deployer).get(place.app) not in ("running", "restarting"):
        place.start()
        end = monotonic() + START_WAIT
        while not place.answers()[0] and monotonic() < end and not place.stopped():
            sleep(0.5)
    if place.points_at() != place.target:
        place.point(place.target)
