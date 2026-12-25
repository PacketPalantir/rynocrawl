"""The test files one part of CI's service job runs.

    python3 -I tests/parts.py <part> <parts>

prints the tests/*_test.py paths of part <part> of <parts>, counted from 1, one
a line, in name order. The files go to the parts by their time in CI: longest
first, each to the part with the least time so far, so the parts end close
together. A file SECONDS does not list counts as the median of those it does,
so a new file lands in a part with no edit here. Part 1 also runs the smoke
check and parses the egress rules, which FIRST counts. NOT_IN_CI, from the
environment, names files no part runs, as the service job's env sets it.

SECONDS is each file's time in Forgejo's service job, read from the job's log:
each "== tests/<file>" line is timestamped as that file ends. Refresh it when
one part runs well past the others. The split is by time alone, and moves
files between parts as it changes, so every file must pass in any part.
"""

import glob
import os
import statistics
import sys

SECONDS = {
    "api": 104,
    "clipboard": 188,
    "content": 68,
    "engines": 16,
    "extract": 80,
    "fingerprint": 20,
    "gate": 48,
    "grace": 27,
    "guard": 29,
    "handoff": 115,
    "handoff_door": 257,
    "headers": 10,
    "input": 62,
    "limits": 56,
    "live": 118,
    "load": 164,
    "logs": 10,
    "map": 125,
    "pdf": 32,
    "recovery": 85,
    "session": 200,
    "session_many": 119,
    "text": 201,
    "urls": 11,
    # The service job's install has no X server, so vnc_test.py runs only the
    # tests that need none. The vnc job runs the rest.
    "vnc": 4,
}

# Part 1's smoke check and egress rules, in seconds.
FIRST = 60


def split(names, count):
    """names, the test files' short names, in count lists of near-equal time."""
    known = [SECONDS[n] for n in names if n in SECONDS]
    default = statistics.median(known) if known else 60
    load: list[float] = [FIRST] + [0.0] * (count - 1)
    parts: list[list[str]] = [[] for _ in range(count)]
    for name in sorted(names, key=lambda n: (-SECONDS.get(n, default), n)):
        i = min(range(count), key=lambda k: (load[k], k))
        load[i] += SECONDS.get(name, default)
        parts[i].append(name)
    return parts


def main():
    if len(sys.argv) != 3 or not all(a.isdigit() for a in sys.argv[1:]):
        sys.exit("usage: python3 -I tests/parts.py <part> <parts>")
    part, count = int(sys.argv[1]), int(sys.argv[2])
    if not 1 <= part <= count:
        sys.exit("part %d is not one of 1 to %d" % (part, count))
    skip = set(os.environ.get("NOT_IN_CI", "").split())
    here = os.path.dirname(os.path.abspath(__file__))
    names = [os.path.basename(f)[: -len("_test.py")] for f in glob.glob(os.path.join(here, "*_test.py"))]
    names = [n for n in names if n not in skip]
    for name in sorted(split(names, count)[part - 1]):
        print("tests/%s_test.py" % name)


if __name__ == "__main__":
    main()
