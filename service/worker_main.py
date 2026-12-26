"""rynocrawl's worker: python -I worker_main.py, started by rynocrawl/worker.py.

It runs one job at a time for the service, which kills it when a job runs too
long. Each message on stdin and stdout is its length, 8 bytes big-endian, then
that much JSON. The worker says {"ready": 1}, then answers each {"job": name,
"payload": {...}} with {"result": {...}}, or {"error": text, "kind": class}
when the job raised. A job may call progress() first, any number of times, and
the service keeps the last report for when it has to kill the job.

A job is a function from its payload, a dict, to its result, a dict, listed
by name in JOBS. The service names the job a worker is for as its one argument,
and the worker imports that job's module (preload) before it says it is ready,
so no job's deadline pays for an import.
"""

import base64
import importlib
import json
import logging
import os
import re
import struct
import sys
import warnings
from typing import BinaryIO

# -I keeps a script's own directory off sys.path. A job that needs the service's
# package imports it from beside this file, as service.py does.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FRAME = struct.Struct(">Q")


class Answers:
    """Where answers go: the pipe that was stdout, which main() opens."""

    pipe: BinaryIO | None = None


def send(message):
    pipe = Answers.pipe
    if pipe is None:
        raise RuntimeError("send() before main()")
    data = json.dumps(message, separators=(",", ":")).encode()
    pipe.write(FRAME.pack(len(data)) + data)
    pipe.flush()


def progress(at):
    """Report where the job has got to; at is any JSON value."""
    send({"at": at})


def receive(stream):
    """The next message, or None at the end of the input."""
    head = stream.read(FRAME.size)
    if len(head) < FRAME.size:
        return None
    (size,) = FRAME.unpack(head)
    body = stream.read(size)
    if len(body) < size:
        return None
    return json.loads(body)


def regex(payload):
    """Which of payload's paths a crawl follows: each path must match one of
    the include patterns, if there are any, and none of the exclude patterns,
    by re.search.

    Each pattern runs only on the paths still undecided, as testing each path
    pattern by pattern would, and reports ["include", i] or ["exclude", i]
    before it starts, so a pattern that runs away can be named."""
    paths = payload["paths"]
    alive = list(range(len(paths)))
    include = payload.get("include") or []
    if include:
        matched: list[int] = []
        for i, pattern in enumerate(include):
            if not alive:
                break
            progress(["include", i])
            found = re.compile(pattern)
            rest: list[int] = []
            for j in alive:
                (matched if found.search(paths[j]) else rest).append(j)
            alive = rest
        alive = matched
    for i, pattern in enumerate(payload.get("exclude") or []):
        if not alive:
            break
        progress(["exclude", i])
        found = re.compile(pattern)
        alive = [j for j in alive if not found.search(paths[j])]
    follows = [False] * len(paths)
    for j in alive:
        follows[j] = True
    return {"follows": follows}


def pdf(payload):
    """A PDF's text and metadata, or why it cannot be read (rynocrawl/pdf.py);
    payload["data"] is the file as base64."""
    # Loaded on first use, as each job's module is. document.py imports pdf.py too.
    reader = importlib.import_module("rynocrawl.pdf")
    return reader.read(base64.b64decode(payload["data"]))


def document(payload):
    """Firecrawl's document for one load (rynocrawl/document.py): payload is the
    load's result, the address asked for, the shape's fields, and a PDF's text and
    metadata when it is one. Of a file only the first bytes cross, as base64,
    which is all document() reads of it once its text is in hand."""
    maker = importlib.import_module("rynocrawl.document")
    result = payload["result"]
    if "body" in result:
        result["body"] = base64.b64decode(result["body"])
    shape = maker.Shape(**{k: tuple(v) if isinstance(v, list) else v for k, v in payload["shape"].items()})
    read = payload.get("pdf")
    return maker.document(result, payload["source"], shape, tuple(read) if read else None)


def schema(payload):
    """A json format's schema, checked when its request arrives (rynocrawl/replies.py).
    Only this child and the reply child load jsonschema."""
    return importlib.import_module("rynocrawl.replies").schema_job(payload)


def reply(payload):
    """A model's reply, checked against its schema and scanned (rynocrawl/replies.py). It
    is a job of its own, so a slow schema at the arrival check never holds it up."""
    return importlib.import_module("rynocrawl.replies").reply_job(payload)


JOBS = {"regex": regex, "pdf": pdf, "document": document, "schema": schema, "reply": reply}


def preload(job):
    """Import the module job runs, so a worker started for it pays the import before it
    says it is ready, and never against a job's deadline."""
    if job == "pdf":
        importlib.import_module("rynocrawl.pdf")
    elif job == "document":
        importlib.import_module("rynocrawl.document")
    elif job in ("schema", "reply"):
        importlib.import_module("rynocrawl.replies")


def first_line(exc):
    return ((str(exc).strip().splitlines() or [type(exc).__name__])[0])[:300]


def main():
    # The child shares the service's stderr. A job's libraries log and warn
    # with text from the file they read, as pypdf quotes a PDF's own strings.
    # With no logging set up here, Python's last resort would print those
    # lines into the service's log, newlines and all. So nothing a job logs
    # or warns is printed. An import that fails still prints its traceback.
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    # Answers go out on the pipe that was stdout. What a job prints goes to
    # stderr, where the service cannot mistake it for an answer.
    Answers.pipe = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    try:
        for name in sys.argv[1:]:
            preload(name)
        send({"ready": 1})
        while (message := receive(sys.stdin.buffer)) is not None:
            job = JOBS.get(message.get("job"))
            try:
                if job is None:
                    raise LookupError("there is no job named %r" % message.get("job"))
                send({"result": job(message.get("payload") or {})})
            except Exception as exc:
                send({"error": first_line(exc), "kind": type(exc).__name__})
    except BrokenPipeError:
        pass  # the service went away


if __name__ == "__main__":
    main()
