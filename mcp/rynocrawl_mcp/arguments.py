"""A tool's arguments: Param, the JSON schema the model sees, and the checks each value
from the model passes before a tool runs."""

from __future__ import annotations

from dataclasses import dataclass

from .errors import ToolError


# --- arguments ---------------------------------------------------------------


@dataclass(frozen=True)
class Param:
    """One argument a tool takes: its name, its JSON type ("string[]" for a list of
    strings), the description the model reads, and what its value is checked against."""

    name: str
    kind: str
    desc: str
    required: bool = False
    default: object = None
    lo: int | None = None
    hi: int | None = None
    enum: tuple[str, ...] | list[str] | None = None


def schema(params):
    props, required = {}, []
    for p in params:
        if p.kind == "string[]":
            items: dict[str, object] = {"type": "string"}
            if p.enum:
                items["enum"] = list(p.enum)
            s: dict[str, object] = {"type": "array", "items": items}
        else:
            s = {"type": p.kind}
            if p.enum:
                s["enum"] = list(p.enum)
        s["description"] = p.desc
        if p.default is not None:
            s["default"] = p.default
        if p.lo is not None:
            s["minimum"] = p.lo
        if p.hi is not None:
            s["maximum"] = p.hi
        props[p.name] = s
        if p.required:
            required.append(p.name)
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def clean(tool, args):
    """Check the model's arguments against the tool's parameters; return them with defaults."""
    if not isinstance(args, dict):
        raise ToolError(f"{tool['name']} takes an object of arguments.")
    known = {p.name: p for p in tool["params"]}
    unknown = sorted(set(args) - set(known))
    if unknown:
        raise ToolError(
            f"{tool['name']} has no argument {', '.join(f'`{u}`' for u in unknown)}. "
            f"It takes {', '.join(known)}. This is rynocrawl's own client, not upstream "
            "Firecrawl's, and offers only what rynocrawl acts on."
        )
    out = {}
    for name, p in known.items():
        v = args.get(name)
        if v is None:
            if p.required:
                raise ToolError(f"{tool['name']} needs `{name}`.")
            if p.default is not None:
                out[name] = list(p.default) if isinstance(p.default, list) else p.default
            continue
        out[name] = coerce(name, p, v)
    if "check" in tool:
        tool["check"](out)
    return out


# The service's timeout for a scrape that names none, in milliseconds.
SCRAPE_TIMEOUT = 30_000


def wait_fits(a):
    """scrape's waitFor is at most half of its timeout, the service's default when it names none."""
    wait, timeout = a.get("waitFor", 0), a.get("timeout", SCRAPE_TIMEOUT)
    if wait * 2 > timeout:
        given = "" if "timeout" in a else ", the service's default when timeout is not given"
        raise ToolError(
            f"`waitFor` is at most half of `timeout`, and {wait} is more than half of {timeout}{given}. "
            f"Lower waitFor, or set timeout to {wait * 2} or more."
        )


def wait_ms_fits(a):
    """browser_wait's ms, as the service takes it: 100 to 30000 with text, at most 10000 without."""
    ms = a.get("ms")
    if ms is None:
        return
    if "text" in a and ms < 100:
        raise ToolError("`ms` is the most to wait for text: from 100 to 30000.")
    if "text" not in a and ms > 10_000:
        raise ToolError(
            "`ms` without text is a plain wait of at most 10000; give text to wait longer for it."
        )


def as_string(name, p, v):
    if not isinstance(v, str) or not v.strip():
        raise ToolError(f"`{name}` must be a non-empty string.")
    if p.enum and v not in p.enum:
        raise ToolError(f"`{name}` is one of {', '.join(p.enum)}, not {v}.")
    return v


def as_boolean(name, p, v):
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "false"):
        return v.lower() == "true"
    raise ToolError(f"`{name}` must be true or false.")


def as_integer(name, p, v):
    if isinstance(v, bool):
        raise ToolError(f"`{name}` must be an integer.")
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        raise ToolError(f"`{name}` must be an integer.") from None
    if isinstance(v, float) and v != n:
        raise ToolError(f"`{name}` must be an integer.")
    if p.lo is not None and n < p.lo and p.hi is None:
        raise ToolError(f"`{name}` must be at least {p.lo}.")
    if (p.lo is not None and n < p.lo) or (p.hi is not None and n > p.hi):
        raise ToolError(f"`{name}` must be between {p.lo} and {p.hi}.")
    return n


def as_strings(name, p, v):
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise ToolError(f"`{name}` must be a list of strings.")
    if p.enum:
        bad = [x for x in v if x not in p.enum]
        if bad:
            raise ToolError(f"`{name}` accepts {', '.join(p.enum)}, not {', '.join(bad)}.")
    return v


COERCE = {"string": as_string, "boolean": as_boolean, "integer": as_integer, "string[]": as_strings}


def coerce(name, p, v):
    """The model's value for p, as p's kind; ToolError when it is not one."""
    if p.kind not in COERCE:
        raise AssertionError(p.kind)
    return COERCE[p.kind](name, p, v)
