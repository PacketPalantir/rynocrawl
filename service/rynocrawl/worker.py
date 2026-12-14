"""Work the event loop must not run, in a child process that can be killed.

A runaway regular expression holds the GIL for the whole of one call, so a
thread running it can neither be stopped nor share the loop. A child process
can be killed in the middle of that call. Each job runs in a child,
python -I worker_main.py, and worker_main.py names the jobs:

    result = await worker.run("regex", {...}, timeout=1)

run() raises Timeout when the job outlasts timeout, after killing the child,
and the next call starts a new one. It raises Failed when the job raised, or
when its child died. Each job name has its own child, kept between calls and
running one job at a time, so a slow job of one kind never holds up another's.
With lanes, a job name has that many children, each started when first needed,
so one long job leaves the others a child to run in. timeout counts from when
the job is handed to a child: neither the wait for an earlier job of the same
kind nor the child's start is charged to it. A child loads its job's modules
before it says it is ready (worker_main.preload), so the first job after a
start pays for no import.

A payload and a result are JSON, so bytes go as base64 text. A job may report
where it has got to (worker_main.progress); Timeout.at carries the last report.
"""

import asyncio
import contextlib
import json
import os
import struct
import sys

from .base import log

# Beside the package, as service.py is.
ENTRY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker_main.py")

# Each message is its length, 8 bytes big-endian, then that much JSON. A
# length past FRAME_MAX is a broken child, and reading it would take the memory.
FRAME = struct.Struct(">Q")
FRAME_MAX = 256 * 1024 * 1024

# How long a new child has to import its modules and say it is ready.
START_S = 30


class Timeout(Exception):
    """The job outlasted its timeout, and its child was killed.

    at is the last place the job reported, or None."""

    def __init__(self, job, timeout, at=None):
        super().__init__("the %s job took longer than %gs" % (job, timeout))
        self.job = job
        self.at = at


class Failed(Exception):
    """The job raised, or its child died. kind is the exception's class name, or "" when the child died."""

    def __init__(self, message, kind=""):
        super().__init__(message)
        self.kind = kind


class Broken(Exception):
    """The child's pipe broke or carried something that is not a message."""


async def send(stream, message):
    data = json.dumps(message, separators=(",", ":")).encode()
    stream.write(FRAME.pack(len(data)) + data)
    await stream.drain()


async def receive(stream):
    try:
        (size,) = FRAME.unpack(await stream.readexactly(FRAME.size))
        if size > FRAME_MAX:
            raise Broken("a message of %d bytes" % size)
        message = json.loads(await stream.readexactly(size))
    except (asyncio.IncompleteReadError, ValueError, ConnectionError) as exc:
        raise Broken(type(exc).__name__) from None
    if not isinstance(message, dict):
        raise Broken("a message that is not an object")
    return message


class Child:
    """One job name's child process, started when first needed, one job at a time."""

    def __init__(self, job):
        self.job = job
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            ENTRY,
            self.job,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            hello = await asyncio.wait_for(receive(self.proc.stdout), START_S)
            if hello.get("ready") != 1:
                raise Broken("no ready message")
        except (Broken, TimeoutError) as exc:
            code = await self.stop()
            raise Failed(
                "the worker %s did not start (%s, exit status %s)" % (ENTRY, type(exc).__name__, code)
            ) from None
        except BaseException:
            # Cancelled before it was ready: its ready message would be read as a job's answer.
            await self.stop()
            raise

    async def stop(self):
        """Kill the child, if there is one, and return its exit status."""
        proc, self.proc = self.proc, None
        if proc is None:
            return None
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        return await proc.wait()

    async def exchange(self, payload, place):
        if self.proc is None or self.proc.stdin is None or self.proc.stdout is None:
            raise Broken("no child")
        try:
            await send(self.proc.stdin, {"job": self.job, "payload": payload})
        except ConnectionError as exc:
            raise Broken(type(exc).__name__) from None
        while True:
            message = await receive(self.proc.stdout)
            if "at" in message:
                place[0] = message["at"]
                continue
            return message

    async def run(self, payload, timeout):
        async with self.lock:
            if self.proc is None or self.proc.returncode is not None:
                await self.start()
            place = [None]
            try:
                return await asyncio.wait_for(self.exchange(payload, place), timeout)
            except TimeoutError:
                await self.stop()
                log.info("worker: the %s job ran past %gs, and its child was killed", self.job, timeout)
                raise Timeout(self.job, timeout, place[0]) from None
            except Broken as exc:
                code = await self.stop()
                raise Failed(
                    "the worker exited during the %s job (%s, exit status %s)" % (self.job, exc, code)
                ) from None
            except BaseException:
                # Cancelled mid-job: the child's answer would reach the next caller.
                await self.stop()
                raise


class Lanes:
    """Several children for one job name. A job takes one that is free, or waits for one."""

    def __init__(self, job, count):
        self.children = [Child(job) for _ in range(count)]
        self.free = asyncio.Semaphore(count)

    async def run(self, payload, timeout):
        async with self.free:
            # The semaphore leaves one child unlocked, and nothing awaits between
            # finding it and locking it.
            child = next(c for c in self.children if not c.lock.locked())
            return await child.run(payload, timeout)


children: dict[str, Child] = {}
laned: dict[str, Lanes] = {}


async def run(job, payload, timeout, lanes=1):
    """The result of job on payload, a dict, run in a child of job's within timeout
    seconds. lanes is how many children the job name has, and is read at its first call."""
    if lanes > 1:
        if job not in laned:
            laned[job] = Lanes(job, lanes)
        reply = await laned[job].run(payload, timeout)
    else:
        child = children.get(job)
        if child is None:
            child = children[job] = Child(job)
        reply = await child.run(payload, timeout)
    if "error" in reply:
        raise Failed(str(reply["error"]), str(reply.get("kind") or ""))
    result = reply.get("result")
    if not isinstance(result, dict):
        raise Failed("the %s job answered something that is not an object" % job)
    return result
