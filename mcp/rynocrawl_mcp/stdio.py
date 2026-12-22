"""MCP over stdio: newline-delimited JSON-RPC 2.0 on stdin and stdout, with each
tools/call on a thread of its own."""

from __future__ import annotations

import json
import math
import re
import threading
import traceback

from .arguments import schema
from .instructions import instructions
from .settings import LOG, PROTOCOLS, VERSION
from .state import PROFILE
from .tools import call_tool, offered


# --- MCP over stdio ----------------------------------------------------------

# JSON-RPC's error codes: a line that is not JSON, a message that is not a request, a
# method this server does not have, params the method cannot take, and a fault here.
PARSE_ERROR, INVALID_REQUEST, NO_METHOD, INVALID_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603

# How deep a message may nest. A tool call is four deep. A deeper line is refused before
# the decoder has it: some Pythons' decoders raise RecursionError and others build it.
JSON_DEPTH = 32
JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"', re.S)
JSON_BRACKET = re.compile(r"[\[{\]}]")
# What errors="surrogateescape" makes of a byte that is not UTF-8. No valid input decodes
# to one of these, since UTF-8 has no encoding of a surrogate.
NOT_UTF8 = re.compile("[\udc80-\udcff]")


def too_deep(line):
    """Whether a line of JSON nests deeper than JSON_DEPTH, read without decoding it."""
    depth = 0
    for m in JSON_BRACKET.finditer(JSON_STRING.sub("", line)):
        depth += 1 if m.group() in "[{" else -1
        if depth > JSON_DEPTH:
            return True
    return False


def decode(line):
    """The message on one line of stdin. ValueError when it is not UTF-8, not JSON, or too deep."""
    if NOT_UTF8.search(line):
        raise ValueError("not UTF-8")
    if too_deep(line):
        raise ValueError(f"nested deeper than {JSON_DEPTH}")
    try:
        return json.loads(line)
    except RecursionError:  # unreachable below JSON_DEPTH; kept so that no input ends the process
        raise ValueError("nested too deep") from None


def id_ok(mid):
    """Whether mid can be a request's id: a string, a finite number or null."""
    if isinstance(mid, float):
        return math.isfinite(mid)
    return mid is None or (isinstance(mid, (str, int)) and not isinstance(mid, bool))


def error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def request_of(msg, send):
    """(method, id, params) of a request to answer, or None when msg is dealt with already.

    A message that is no request is answered Invalid request, with its id when it has one
    this server can echo and null when not. A response is not answered, since this server
    sends no requests. A notification, which has no id, is never answered and starts
    nothing: MCP sends tools/call as a request, and a call whose result nobody reads is
    not run.
    """
    if not isinstance(msg, dict) or not id_ok(msg.get("id")):
        send(error(None, INVALID_REQUEST, "Invalid request"))
        return None
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params")
    response = method is None and ("result" in msg or "error" in msg)
    if response or (isinstance(method, str) and "id" not in msg):
        return None
    if not isinstance(method, str) or not isinstance(params, (dict, list, type(None))):
        send(error(mid, INVALID_REQUEST, "Invalid request"))
        return None
    if isinstance(params, list):  # JSON-RPC's params by position, which no method here takes
        send(error(mid, INVALID_PARAMS, "Invalid params: params must be an object"))
        return None
    return method, mid, params or {}


def start_call(params, reply, fail):
    """Run a tools/call on a thread of its own, which is returned; None when it is refused."""
    name = params.get("name")
    if not isinstance(name, str):
        fail(INVALID_PARAMS, "Invalid params: name is a tool's name, a string")
        return None
    if name not in {t["name"] for t in offered()}:
        fail(INVALID_PARAMS, f"Unknown tool: {name[:64]}")
        return None

    def run():
        try:
            result = call_tool(name, params.get("arguments"))
        except Exception:  # call_tool reports a tool's own failure; this is a fault outside it
            traceback.print_exc(file=LOG)
            fail(INTERNAL, "Internal error")
            return
        reply(result)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def handle(msg, send):
    """Answer one message; the thread of a tool call it started, or None."""
    request = request_of(msg, send)
    if request is None:
        return None
    method, mid, params = request

    def reply(result):
        send({"jsonrpc": "2.0", "id": mid, "result": result})

    def fail(code, message):
        send(error(mid, code, message))

    if method == "initialize":
        asked = params.get("protocolVersion")
        reply(
            {
                "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "camoufox" if PROFILE["browser_only"] else "rynocrawl",
                    "version": VERSION,
                },
                "instructions": instructions(),
            }
        )
    elif method == "ping":
        reply({})
    elif method == "tools/list":
        reply(
            {
                "tools": [
                    {"name": t["name"], "description": t["description"], "inputSchema": schema(t["params"])}
                    for t in offered()
                ]
            }
        )
    elif method == "tools/call":
        return start_call(params, reply, fail)
    else:
        fail(NO_METHOD, f"Method not found: {method[:64]}")
    return None


def serve(stdin, stdout):
    """Answer each line of stdin until it closes. No message ends the process: a line that
    cannot be read is a parse error, and a fault in answering one is that message's error."""
    lock = threading.Lock()
    pending = []

    def send(obj):
        line = json.dumps(obj, ensure_ascii=False)
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate, from an id or a page: escape it
            line = json.dumps(obj)
        with lock:
            stdout.write(line + "\n")
            stdout.flush()

    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = decode(line)
        except ValueError:
            send(error(None, PARSE_ERROR, "Parse error"))
            continue
        if msg == []:
            send(error(None, INVALID_REQUEST, "Invalid request"))
        for m in msg if isinstance(msg, list) else [msg]:
            try:
                t = handle(m, send)
            except Exception:
                traceback.print_exc(file=LOG)
                if isinstance(m, dict) and "id" in m:
                    send(error(m["id"] if id_ok(m["id"]) else None, INTERNAL, "Internal error"))
                continue
            if t is not None:
                pending.append(t)
        pending = [t for t in pending if t.is_alive()]
    for t in pending:  # stdin closed: answer the calls in flight before exiting
        t.join()
