"""The json format's schema and a model's reply, checked in a worker process.

A caller's schema is checked when its request arrives (schema_problem). A
model's reply is parsed, matched against the schema and scanned for prompt
injection before a caller sees it (checked_reply). worker_main.py runs each as
a job of its own, schema and reply, so each has its own child. A schema that
holds the arrival check cannot hold up a reply whose model call is made.
jsonschema is imported here alone. Only those two workers load it.

A schema's pattern runs as a regular expression over the model's output. A
schema can also refer to itself. Either can hold a process for as long as it
likes, which the service's event loop cannot afford. The worker can be killed.

The validator is given a registry with no retrieval, for the schema and for
the metaschema it is checked against. A $ref that names anything outside the
schema is Unresolvable. Nothing is fetched. A $ref that does not start with "#"
is refused when the request arrives, so a schema never gets that far.
"""

import json
import math
import re

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from jsonschema.validators import validator_for
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from .injection import CUT_MARK, injection_rules, spelled, split_runs, text_rules

# A registry with no retrieve function: a URI it does not hold is Unresolvable.
# jsonschema's default registry fetches a remote $ref over the network.
NO_RETRIEVAL: Registry = Registry()

# The reply's longest message to a caller, cut at this many characters.
SAID_MAX = 300

# Whitespace: a string without any, such as a URL or a slug, is read spelled() too.
SPACE = re.compile(r"\s")


def validator(schema):
    """A validator for schema, by the draft its $schema names, 2020-12 when it names none."""
    cls = validator_for(schema, default=Draft202012Validator)
    return cls(schema, registry=NO_RETRIEVAL)


# The keywords whose value is data, and those whose value maps names to schemas, where
# a key such as default is a name.
DATA = ("const", "enum", "default", "examples")
NAMES = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies")


def refs(schema, data=True):
    """Every $ref, $dynamicRef and $recursiveRef string anywhere in schema, or without
    data, those outside the values of DATA.

    The data under const, enum, default and examples is read too. A $ref that
    starts with # can point into that data, and the validator then follows what
    it finds there as a schema. A property named enum or default is a schema of
    its own, and its $ref is followed as any other."""
    return [
        value
        for node in objects(schema, data)
        for key, value in node.items()
        if key in ("$ref", "$dynamicRef", "$recursiveRef") and isinstance(value, str)
    ]


def objects(schema, data=True):
    """Every object in schema, itself included, or without data, those outside the values
    of DATA. A property named as one of those keywords is a schema like any other."""
    stack = [(schema, False)]
    while stack:
        node, names = stack.pop()
        if isinstance(node, list):
            stack.extend((item, False) for item in node)
        elif isinstance(node, dict):
            yield node
            for key, value in node.items():
                if data or names or key not in DATA:
                    stack.append((value, not names and key in NAMES))


def rebased(schema):
    """Whether anything below schema's root holds an $id, or a draft 4 id. A reference
    under one is read against it, and not against the root. An id in example data
    is a value, and says nothing."""
    return any(
        isinstance(node.get("$id"), str) or isinstance(node.get("id"), str)
        for node in objects(schema, data=False)
        if node is not schema
    )


def dangling(schema, named):
    """The first of named, references that start with #, that points at nothing in schema,
    or None. A schema that is rebased() is left to the reply's check, since a reference
    in it may be good against an $id and not against the root."""
    if not named or rebased(schema):
        return None
    root = Resource.from_contents(schema, default_specification=DRAFT202012)
    resolver = NO_RETRIEVAL.resolver_with_root(root)
    for ref in named:
        try:
            resolver.lookup(ref)
        except Unresolvable:
            return ref
    return None


def short(text):
    return text.strip().splitlines()[0][:SAID_MAX] if text.strip() else ""


def schema_problem(schema):
    """Why schema cannot be used, in the words a 400 gives, or None when it can.

    It must be valid JSON Schema by the metaschema of its draft, with formats
    checked. A pattern must compile. Each reference must point at something inside it:
    one that does not would otherwise be found after the model's call is made.
    """
    named = refs(schema)
    for ref in named:
        if not ref.startswith("#"):
            return (
                "the schema's $ref %r points outside it. A $ref here starts with #, such as "
                "#/$defs/item: nothing is fetched" % ref[:200]
            )
    cls = validator_for(schema, default=Draft202012Validator)
    meta_cls = validator_for(cls.META_SCHEMA, default=cls)
    meta = meta_cls(cls.META_SCHEMA, format_checker=meta_cls.FORMAT_CHECKER, registry=NO_RETRIEVAL)
    try:
        error = best_match(meta.iter_errors(schema))
    except RecursionError:
        return "the schema nests too deeply to check"
    if error is None:
        # A $ref in example data is followed only when another points into that data,
        # so one that resolves to nothing there is the reply's check to find.
        lost = dangling(schema, refs(schema, data=False))
        return lost and "the schema's $ref %r points at nothing in it" % lost[:200]
    where = "/".join(str(p) for p in error.absolute_path)
    at = " at " + where if where else ""
    return "the schema is not valid JSON Schema%s: %s" % (at, short(error.message))


def pieces(value, out):
    """Each key and string in value, in document order, into out as (text, whether it is a key)."""
    if isinstance(value, str):
        out.append((value, False))
    elif isinstance(value, list):
        for item in value:
            pieces(item, out)
    elif isinstance(value, dict):
        for key, item in value.items():
            out.append((key, True))
            pieces(item, out)
    return out


def own_rules(text, key):
    """The rules one key or string trips alone. A key, or a string with no whitespace, is
    also read as spelled() reads a link: percent-decoded, and as its words. Prose is
    not. spelled() drops its full stops, which end a phrase."""
    hit = set(text_rules(text))
    if key or (text and not SPACE.search(text)):
        hit.update(injection_rules(spelled(text)))
    return hit


def tripped(found):
    """{index: rules} for each of found's pieces that trips a rule: alone, or in a phrase
    split across pieces. The pieces are read again joined in document order, as a page's
    lines are rejoined, without those that trip alone. A phrase found joined takes every
    piece from its first word to its last."""
    hits: dict[int, set[str]] = {}
    lines: list[str] = []
    owner: list[int] = []
    for i, (text, key) in enumerate(found):
        hit = own_rules(text, key)
        if hit:
            hits[i] = hit
        for line in text.split("\n"):
            lines.append(line)
            owner.append(i)
    taken = [j for j, i in enumerate(owner) if i in hits]
    for first, last, hit in split_runs(lines, taken):
        for j in range(first, last + 1):
            hits.setdefault(owner[j], set()).update(hit)
    return hits


def rebuilt(value, hits, at):
    """(value with the pieces in hits cut, how many were cut). at holds the index of the
    next piece, counted as pieces() counts them. A string becomes the marker. An entry
    whose key is in hits is left out, and counts once."""
    if isinstance(value, str):
        i = at[0]
        at[0] += 1
        return (CUT_MARK % ", ".join(sorted(hits[i])), 1) if i in hits else (value, 0)
    if isinstance(value, list):
        out, n = [], 0
        for item in value:
            kept, m = rebuilt(item, hits, at)
            out.append(kept)
            n += m
        return out, n
    if isinstance(value, dict):
        entries, n = {}, 0
        for key, item in value.items():
            i = at[0]
            at[0] += 1
            kept, m = rebuilt(item, hits, at)
            if i in hits:
                n += 1
            else:
                entries[key] = kept
                n += m
        return entries, n
    return value, 0


def scanned(value, cut, rules):
    """(value with each string and key scanned, how many were cut). rules gains what tripped.

    Each key and string is read alone, then all of them joined in document order. A
    phrase split across sibling values, list items, or a key and its value is found
    there. With cut, a string that trips a rule, alone or in such a phrase, becomes the
    marker. An entry whose key does is left out."""
    hits = tripped(pieces(value, []))
    for hit in hits.values():
        rules.update(hit)
    if not cut or not hits:
        return value, 0
    return rebuilt(value, hits, [0])


class NotFinite(ValueError):
    """A reply that holds NaN, Infinity or a number too large for a float."""


def finite(text):
    """A JSON number's text as a float, which must be finite."""
    value = float(text)
    if not math.isfinite(value):
        raise NotFinite(text)
    return value


def not_json(text):
    raise NotFinite(text)


def parsed(text):
    """(the reply's JSON value, None), or (None, why it cannot be read).

    Python's parser takes NaN and Infinity, and reads 1e999 as infinity. JSON has
    none of them, and the scrape's answer would carry them on as Infinity, which
    a caller's own parser refuses with the whole answer."""
    try:
        return json.loads(text, parse_float=finite, parse_constant=not_json), None
    except RecursionError:
        return None, "the reply nests too deeply to read"
    except NotFinite:
        return None, "the reply holds NaN, Infinity or a number too large for JSON"
    except ValueError:
        return None, "the reply is not JSON"


def mismatch(value, schema, want_object):
    """Why value does not match schema, or None. With no schema, want_object asks for an
    object. A mismatch is named by the part of the caller's schema it fails, and never
    quotes the reply."""
    if schema is None:
        return "the reply is not a JSON object" if want_object and not isinstance(value, dict) else None
    try:
        error = best_match(validator(schema).iter_errors(value))
    except Unresolvable:
        return "the schema holds a $ref that does not resolve inside it"
    except RecursionError:
        return "the reply could not be checked: the schema refers to itself without end"
    if error is None:
        return None
    where = "/".join(str(p) for p in error.relative_schema_path)
    return "the reply does not match the schema (it fails %s)" % (where or "the schema")


def checked_reply(text, schema, cut, want_object=False):
    """A model's reply as {"value", "rules", "cut"}, or {"problem"} when it is not JSON or
    does not match schema.

    The problem is said in the service's own voice. The model wrote the reply from
    the page, so it is never quoted."""
    value, why = parsed(text)
    if why is None:
        why = mismatch(value, schema, want_object)
    if why is not None:
        return {"problem": why}
    rules: set[str] = set()
    try:
        value, n = scanned(value, cut, rules)
    except RecursionError:
        return {"problem": "the reply nests too deeply to read"}
    return {"value": value, "rules": sorted(rules), "cut": n}


def schema_job(payload):
    """worker_main's schema job: {"schema": ...}, a caller's schema, checked."""
    return {"problem": schema_problem(payload["schema"])}


def reply_job(payload):
    """worker_main's reply job: {"reply": text, "schema": ..., "cut": ..., "object": ...},
    a model's reply, checked."""
    return checked_reply(
        payload["reply"], payload.get("schema"), bool(payload.get("cut")), bool(payload.get("object"))
    )
