"""Checks that the two copies of each workflow differ only as recorded.

Forgejo runs .forgejo/workflows and GitHub runs .github/workflows, and every
workflow is kept in both. Where they must differ (runner labels, git's
username and safe.directory, the service job's source download, the token
`camoufox fetch` gets on GitHub, which copy's change runs everything), the
difference is recorded beside this file as <workflow>.diff: the lines a
zero-context diff of the Forgejo copy against the GitHub copy shows, without
its @@ lines, so a difference that only moves is no change. The gate fails
when a copy changes in a way its record does not show: a change made to one
copy and not the other.

    python3 .github/workflow-diffs/check.py           # check
    python3 .github/workflow-diffs/check.py --write   # record the copies as they are

After a deliberate change to one copy, run --write and commit the .diff with
the change. A workflow that runs on GitHub alone is named in GITHUB_ONLY, with
the reason, and has no record. The diff is Python's difflib. Apple's diff and GNU diff align some
changes differently, so a record written with diff(1) on a Mac could fail in
CI.

Exits 0 when every pair matches its record, 1 when one does not, and 2 on a
usage error. The last line says which.
"""

import difflib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FORGEJO = ROOT / ".forgejo" / "workflows"
GITHUB = ROOT / ".github" / "workflows"
WRITE = "python3 .github/workflow-diffs/check.py --write"
HEADER = (
    "# How .github/workflows/{name} differs from .forgejo/workflows/{name}: the lines\n"
    "# a zero-context diff shows, without its @@ lines. The gate compares the two copies\n"
    "# with this. After a deliberate change to one copy, regenerate it:\n"
    "#   " + WRITE + "\n"
)
# Workflows kept in .github/workflows alone, each with the reason. One of them
# found in .forgejo/workflows too fails the check.
GITHUB_ONLY = {
    "image.yml": "it builds the image on the runner's own Docker, and Forgejo's runner gives a job none",
    "release.yml": "it publishes the release image to GitHub's registry, signed through GitHub's OIDC token",
}


def workflows(folder: Path) -> set[str]:
    return {p.name for p in folder.iterdir() if p.suffix in (".yml", ".yaml")} if folder.is_dir() else set()


def difference(name: str) -> list[str]:
    """The lines that differ between the two copies of name: - for Forgejo's, + for GitHub's."""
    forgejo = (FORGEJO / name).read_text(encoding="utf-8").splitlines()
    github = (GITHUB / name).read_text(encoding="utf-8").splitlines()
    out = []
    matcher = difflib.SequenceMatcher(None, forgejo, github, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            out += ["-" + line for line in forgejo[i1:i2]]
            out += ["+" + line for line in github[j1:j2]]
    return out


def recorded(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]


def check(name: str) -> list[str]:
    """What is wrong with one workflow's pair of copies, or nothing."""
    if name in GITHUB_ONLY:
        if (FORGEJO / name).is_file():
            return ["%s is in .forgejo/workflows, and GITHUB_ONLY names it as GitHub's alone." % name]
        return []
    record = HERE / (name + ".diff")
    if not (FORGEJO / name).is_file() or not (GITHUB / name).is_file():
        where = ".forgejo/workflows" if (FORGEJO / name).is_file() else ".github/workflows"
        return ["%s is only in %s. Every workflow is kept in both copies." % (name, where)]
    if not record.is_file():
        return ["%s: nothing records how its copies differ (%s)." % (name, record.relative_to(ROOT))]
    now, then = difference(name), recorded(record)
    if now == then:
        return []
    shown = difflib.unified_diff(then, now, "recorded", "now", n=1, lineterm="")
    return [
        "%s: the copies differ other than as %s records." % (name, record.relative_to(ROOT)),
        "Each line below is a line of that record: + is a difference it lacks, - one they no longer have.",
        *("    " + line for line in shown),
    ]


def main(argv: list[str]) -> int:
    if argv not in ([], ["--write"]):
        print("usage: python3 .github/workflow-diffs/check.py [--write]")
        return 2
    names = sorted(workflows(FORGEJO) | workflows(GITHUB))
    paired = [name for name in names if name not in GITHUB_ONLY]
    stale = sorted(p for p in HERE.glob("*.diff") if p.name.removesuffix(".diff") not in paired)
    if argv == ["--write"]:
        unpaired = 0
        for name in paired:
            if not (FORGEJO / name).is_file() or not (GITHUB / name).is_file():
                print("not written: %s" % check(name)[0])
                unpaired += 1
                continue
            body = "".join(line + "\n" for line in difference(name))
            (HERE / (name + ".diff")).write_text(HEADER.format(name=name) + body, encoding="utf-8")
            print("wrote %s" % (HERE / (name + ".diff")).relative_to(ROOT))
        for path in stale:
            path.unlink()
            print("removed %s: no workflow of that name with two copies" % path.relative_to(ROOT))
        return 1 if unpaired else 0
    problems = [line for name in names for line in check(name)]
    problems += ["%s: no workflow of that name with two copies." % p.relative_to(ROOT) for p in stale]
    if not problems:
        for name in names:
            if name in GITHUB_ONLY:
                print("%s runs on GitHub alone: %s" % (name, GITHUB_ONLY[name]))
        print("the two copies of %d workflows differ only as recorded" % len(paired))
        return 0
    # The fix first: the gate's report keeps only the first lines.
    print(
        "If the change is deliberate, record it with `%s` and commit the .diff files with it."
        " If not, make the same change to the other copy.\n" % WRITE
    )
    print("\n".join(problems))
    print("the workflow copies differ other than as recorded")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
