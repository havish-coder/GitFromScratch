"""One container for one job (M7 contract, section 8).

Invariant: a container made here carries our label from its first moment and gets the files and
the commands, nothing else. Only containers with our label are ever removed. Each also has a
name of its own, so one can be removed even when `create` timed out before saying its id.
"""

import subprocess
import uuid

MEMORY = "1g"
PIDS = 256
LABEL = "tinyforge.runner"
TIMEOUT = 60  # seconds for one docker command; a step has no limit here
COPY_TIMEOUT = 600  # up to 512 MiB of files

# Ctrl-C in the terminal must reach only the runner: a step that died of it would be reported
# as failed, though the job should just go back in the queue.
if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
    APART = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    APART = {"start_new_session": True}


class Refused(Exception):
    """There is no container, and this says why."""


def _docker(*args, stdin=subprocess.DEVNULL, timeout=None):
    """Run one docker command without a shell. A hanging Docker raises TimeoutExpired."""
    return subprocess.run(["docker", *args], stdin=stdin, capture_output=True,
                          timeout=timeout or TIMEOUT, **APART)


def _checked(*args, **kwargs):
    done = _docker(*args, **kwargs)
    if done.returncode:
        lines = done.stderr.decode(errors="replace").strip().splitlines()
        raise Refused(f"Docker didn't start it: {lines[-1] if lines else done.returncode}")


def ready():
    try:
        return _docker("version", "--format", "{{.Server.Version}}", timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def clean_up(runner):
    """Remove the containers a dead runner of this name left behind."""
    found = _docker("ps", "-aq", "--filter", f"label={LABEL}={runner}").stdout.decode().split()
    if found:
        _docker("rm", "-f", *found)


class Box:
    def __init__(self, runner, job, files):
        """`files` is an open binary file with the tar. Nothing half-made stays."""
        # A name of our own: if `create` times out, we can still remove what it made.
        self.name = f"tinyforge-{uuid.uuid4().hex}"
        self._exec = None
        try:
            self._create(runner, job)
            files.seek(0)
            _checked("cp", "-a", "-", f"{self.name}:/", stdin=files, timeout=COPY_TIMEOUT)
            _checked("start", self.name)
        except (OSError, subprocess.TimeoutExpired) as error:
            self.close()
            raise Refused(f"Docker didn't start it: {type(error).__name__}") from None
        except BaseException:
            self.close()
            raise

    def _create(self, runner, job):
        image = job["image"]
        try:
            _checked(
                "create", "--name", self.name, "--pull", "never", "--label", f"{LABEL}={runner}",
                "--init", "--network", "none", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--user", "1000:1000",
                "--memory", MEMORY, "--memory-swap", MEMORY, "--cpus", "2",
                "--pids-limit", str(PIDS), "--env", "HOME=/tmp", "--env", "CI=true",
                "--env", "PYTHONUNBUFFERED=1", "--env", f"TINYFORGE_COMMIT={job['commit']}",
                # "--" so that an image name can never be read as an option
                "--workdir", "/work", "--", image, "sleep", "infinity",
            )
        except Refused as error:
            if "no such image" not in str(error).lower():
                raise
            raise Refused(f'the image "{image}" isn\'t on this runner: '
                          "its owner has to pull or build it") from None

    def run(self, command, write):
        """Run one step, giving its output to `write` as it comes. The exit code."""
        # One argument that begins with "exec", so the step's text is never read as an option.
        self._exec = subprocess.Popen(
            ["docker", "exec", self.name, "sh", "-ec", "exec 2>&1\n" + command],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **APART,
        )
        with self._exec as process:
            try:
                while data := process.stdout.read1(65536):
                    write(data)
                return process.wait()
            finally:
                process.kill()  # does nothing once it has ended

    def why(self, code):
        """The reason for an exit code that only the container knows, else None."""
        if code != 137:  # killed; asked only then, because Docker's flag stays set
            return None
        try:
            state = _docker("inspect", "--format", "{{.State.OOMKilled}}", self.name)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return "ran out of memory" if state.stdout.strip() == b"true" else None

    def close(self):
        """Delete the container, which ends a running step. Safe to call twice; never raises."""
        try:
            _docker("rm", "-f", self.name)
        except (OSError, subprocess.TimeoutExpired):
            pass  # clean_up removes it at the next start
        if self._exec:
            self._exec.kill()  # in case Docker didn't end it
