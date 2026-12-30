"""The demo project: its own tests, its server as a program, and the files TinyForge reads.

scikit-learn isn't needed: without it, tests/stand_in does the same few things.
"""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRICES = ROOT / "examples" / "prices"


def environment(**more):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "127.0.0.1", **more}
    if importlib.util.find_spec("sklearn") is None:
        env["PYTHONPATH"] = str(ROOT / "tests" / "stand_in")
    return env


def test_its_own_tests_pass():
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                          cwd=PRICES, env=environment(), capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_files_for_tinyforge_can_be_read():
    from forge import deploy_file, workflow

    config = deploy_file.read((PRICES / ".tinyforge" / "deploy.yml").read_bytes())
    assert (config["image"], config["start"]) == ("tinyforge/job", "python -m prices.serve")
    assert (config["port"], config["smoke"]) == (8000, "/health")
    for path in (PRICES / ".tinyforge" / "workflows").iterdir():
        workflow.read(path.read_bytes(), path.name)


def test_the_start_command_serves():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen([sys.executable, "-m", "prices.serve"], cwd=PRICES,
                               env=environment(PORT=str(port)),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        end = time.monotonic() + 30
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as reply:
                    assert json.load(reply) == {"status": "ok"}
                break
            except OSError:
                assert process.poll() is None and time.monotonic() < end
                time.sleep(0.1)
    finally:
        process.kill()
        process.wait()
