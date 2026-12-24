"""Run one part of the test files: `python .github/run_tests.py <part> <parts>`.

The parts are made from the files found in tests/, not from a list somebody keeps. So a new
test file always lands in exactly one part, and none can be forgotten.
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Rough seconds of the slow files. They only balance the parts; a wrong number is harmless.
SECONDS = {
    "test_remote_http.py": 310,
    "test_merge.py": 120,
    "test_remote_sync.py": 100,
    "test_diff.py": 80,
    "test_reset.py": 75,
    "test_graph.py": 75,
    "test_switch.py": 70,
    "test_commit.py": 60,
    "test_api_transfer.py": 60,
    "test_story.py": 60,
    "test_auth.py": 55,
    "test_merge_stops.py": 50,
    "test_transfer.py": 50,
    "test_log.py": 45,
    "test_remote_commands.py": 45,
}


def split(files, parts):
    """Slowest file first, each into the part that has the least work so far."""
    seconds = {file: SECONDS.get(file.name, 25) for file in files}
    groups, work = [[] for _ in range(parts)], [0] * parts
    for file in sorted(files, key=lambda file: (-seconds[file], file)):
        least = work.index(min(work))
        groups[least].append(file)
        work[least] += seconds[file]
    return groups


def main(part, parts):
    if not 1 <= part <= parts:
        sys.exit(f"no part {part} of {parts}")
    files = split(sorted((ROOT / "tests").rglob("test_*.py")), parts)[part - 1]
    names = [file.relative_to(ROOT).as_posix() for file in files]
    if not names:  # pytest without names would run everything
        sys.exit(f"part {part} of {parts} has no test files")
    print(f"part {part} of {parts}:", *names, sep="\n  ", flush=True)
    command = [sys.executable, "-m", "pytest", "-q", "-rs", "--durations=5", *names]
    run = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for raw in run.stdout:
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()
        line = raw.decode(errors="replace").strip()
        if re.match(r"SKIPPED \[\d+\]", line):  # GitHub shows a notice on the run's page
            print(f"::notice title=Skipped test::{line}", flush=True)
    return run.wait()


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]), int(sys.argv[2])))
