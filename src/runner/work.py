"""One job from start to end (M7 contract, section 8).

Three threads, one job each: the steps thread runs the job and only appends to the log, the
clock ends it when its time is over, and the caller's thread sends the log and the result.
So a slow server never stops a step, and a long step never stops the heartbeats.
"""

import errno
import tempfile
import threading
import time
from time import monotonic

from runner.box import Gone, Refused
from runner.client import Rejected, Stop, Unreachable

SEND_EVERY = 2  # seconds between pieces of new log
BEAT_EVERY = 10  # seconds between empty pieces when there is nothing new
RETRY_EVERY = 5
GIVE_UP_AFTER = 3600  # seconds without an answer
LIMIT = 600  # seconds of running time
MAX_TICK = 5  # a longer tick is a gap (the computer slept), not running time
MAX_LOG = 4 * 1024 * 1024
PIECE = 64 * 1024
TICK = 0.02  # how often the clock and the sender look around
NOTE = b"\n[the log is full: the rest is not kept]\n"
TOO_LONG = "took more than 10 minutes"

QUIT = threading.Event()  # set once by the program when it is ending


class Log:
    """The whole log of this try. Bytes are only appended, so any piece can be sent again."""

    def __init__(self):
        self.data = bytearray()
        self.full = False
        self.lock = threading.Lock()

    def write(self, data):
        with self.lock:
            if self.full:
                return
            room = MAX_LOG - len(NOTE) - len(self.data)
            if len(data) > room:
                self.full = True
                data = data[:room] + NOTE
            self.data += data

    def step(self, command):
        if self.data and not self.data.endswith(b"\n"):
            self.write(b"\n")
        self.write(b"$ " + command.encode(errors="replace") + b"\n")

    def piece(self, start):
        with self.lock:
            return bytes(self.data[start:start + PIECE])


class Job:
    """`ending` is set at most once: why the job has to end without its steps' own result."""

    def __init__(self, client, job, open_box):
        self.client, self.job, self.open_box = client, job, open_box
        self.log = Log()
        self.result = None  # (state, reason) as the steps came out
        self.error = None
        self.ending = None  # "stop", "time", "given up", "quit" or "gone"
        self.ended = threading.Event()
        self.box = None
        self.lock = threading.Lock()  # for `ending` and `box`

    def end(self, ending):
        """Closing the box is what ends a running step."""
        with self.lock:
            if self.ending:
                return
            self.ending = ending
            self.ended.set()
            box = self.box
        if box:
            box.close()

    # --- the steps thread ----------------------------------------------------------------

    def steps(self):
        try:
            with tempfile.TemporaryFile() as files:
                self.result = self.run_steps(files)
        except Stop:
            self.end("stop")
        except Gone:
            self.end("gone")
        except Refused as error:
            self.result = ("failure", str(error))
        except Rejected as error:
            if error.status == 422:  # the server can't pack these files
                self.result = ("failure", error.reason)
            else:
                self.end("given up")
        except BaseException as error:
            self.error = error  # the caller's thread raises it
        finally:
            if self.box:
                self.box.close()

    def run_steps(self, files):
        while not self.ended.is_set():
            try:
                self.client.files(self.job, files)
                break
            except Unreachable:
                self.ended.wait(RETRY_EVERY)
        if self.ended.is_set():
            return None
        files.seek(0)
        box = self.open_box(self.job, files)
        with self.lock:
            self.box = box
        for number, command in enumerate(self.job["steps"], 1):
            if self.ended.is_set():
                return None
            self.log.step(command)
            try:
                code = box.run(command, self.log.write)
            except OSError as error:  # the system didn't start `docker exec`
                # Windows says 206, others E2BIG: the command line is too long.
                if getattr(error, "winerror", None) == 206 or error.errno == errno.E2BIG:
                    why = "is too long for this computer"
                else:
                    why = f"couldn't be started: {type(error).__name__}"
                return ("failure", f"step {number} {why}")
            if code:
                return ("failure", f"step {number} {box.why(code) or f'ended with {code}'}")
        return ("success", None)

    # --- the clock -----------------------------------------------------------------------

    def clock(self, steps):
        """Add up the running time in small ticks, so that a gap counts as MAX_TICK only."""
        used, last = 0, monotonic()
        while steps.is_alive():
            steps.join(TICK)
            now = monotonic()
            used += min(now - last, MAX_TICK)
            last = now
            if used > LIMIT and steps.is_alive():  # steps that are done were in time
                self.end("time")

    # --- the caller's thread -------------------------------------------------------------

    def report(self, steps):
        """Send the log while the steps run, then the result.

        Invariant: the first `sent` bytes of the log are on the server, by its own count.
        """
        sent = 0
        tried = monotonic()  # the last request
        silent_since = None  # the first request without an answer
        while True:
            done = not steps.is_alive()  # first: the steps thread may set `ending` as it dies
            if QUIT.is_set():
                self.end("quit")
            if self.ending == "gone":
                return "its container was removed: nothing reported, the job will run again"
            if self.ending in ("stop", "quit", "given up"):
                return self.ending
            if done and self.error and not self.ending:
                raise self.error
            new = len(self.log.data) - sent
            idle = monotonic() - tried
            if silent_since is not None:
                due = idle >= RETRY_EVERY
            else:
                due = done or new >= PIECE or idle >= (SEND_EVERY if new else BEAT_EVERY)
            if not due:
                time.sleep(TICK)
                continue
            try:
                if not done or new:
                    sent = self.client.log(self.job, sent, self.log.piece(sent))
                else:
                    return self.finish()
                silent_since = None
            except Unreachable:
                if silent_since is None:
                    silent_since = monotonic()
                elif monotonic() - silent_since >= GIVE_UP_AFTER:
                    self.end("given up")
            except Stop:
                self.end("stop")
            except Rejected:
                self.end("given up")
            tried = monotonic()

    def finish(self):
        state, reason = ("failure", TOO_LONG) if self.ending == "time" else self.result
        if reason:
            reason = " ".join(reason.split())[:200]  # the server takes one line
        self.client.finish(self.job, state, reason)
        return f"{state}: {reason}" if reason else state


def do(client, job, open_box):
    """Run one job and tell the server. Returns what happened, in words for the terminal.

    The box is closed when this returns or raises.
    """
    this = Job(client, job, open_box)
    steps = threading.Thread(target=this.steps, daemon=True)
    steps.start()
    threading.Thread(target=this.clock, args=(steps,), daemon=True).start()
    try:
        return this.report(steps)
    finally:
        if steps.is_alive():
            this.end("quit")
        steps.join()
