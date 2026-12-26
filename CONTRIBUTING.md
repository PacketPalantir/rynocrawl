# Contributing

## Reporting a bug

Open an issue with the request you sent, the response you received and the
rynocrawl commit you are running. Report security problems privately, as
described in [SECURITY.md](SECURITY.md).

## Submitting a pull request

1. Run the tests described in [docs/development.md](docs/development.md#tests).
2. Run `uv run ruff format` before committing.
3. If you change a workflow, make the same change to its other copy, and run
   `python3 .github/workflow-diffs/check.py`.
   [docs/development.md](docs/development.md#the-workflow-copies) explains
   the copies.
4. Open the pull request against `main`.

CI runs the `gate` and `service` jobs on every pull request, and both must pass
before it is merged. Workflows from outside contributors run after a
maintainer approves them.

## What a change should do

A change should make the project easier to understand, safer, more reliable or
materially easier to maintain. If it does none of these, question whether it
belongs.

- Every abstraction solves a concrete, current problem. Avoid speculative
  functionality and premature extensibility.
- Prefer established, idiomatic solutions over custom machinery. Do not add
  complexity to demonstrate thoroughness.
- Leave well-written, functional code alone, and do not manufacture work when
  reviewing it. Prefer removing unnecessary code when that preserves
  functionality, security and correctness.
- Challenge assumptions, a maintainer's included, and reject poor ideas.
- Be explicit about limitations, uncertainty and unverified behavior.

## Security decisions

- Every security control addresses an identifiable threat. Before changing one,
  name the failure it prevents and where the code enforces it. Ask what could
  still go wrong if another check failed, or if the state changed while the code
  waited.
- Keep independent controls. The Guard checks each destination, and the egress
  rules restrict a connection that never reaches the Guard. Neither replaces the
  other.
- When several paths interpret the same rule differently, move the decision into
  the smallest existing component that owns it, and apply it wherever it is
  needed. Check it again after a wait if the answer can change.
- The service decides session access and handoff state. A client never does.

## Fixing a bug

1. Reproduce it first, with a test that fails for the right reason.
2. Make the smallest clear fix. Add a dependency, a setting or an abstraction
   only when you can name the concrete problem it solves today.
3. Test the intended success case, and the refusal or failure case. Test
   observable behavior.
4. For a race, control the order of events with an event, a lock or a stub.
   Do not rely on sleeps: they pass on a fast machine and fail in CI.

## Comments and documentation

Write for technically competent people.

- Use the technical term when it is clearer. Name the actor, the action and the
  consequence: "During a handoff, the service rejects agent navigation requests
  with HTTP 409 `HANDOFF_LIVE`." Avoid phrases the reader has to decode, such as
  "the session it walled".
- Keep configuration names, units, status codes, exceptions and recovery steps
  exact.
- Document decisions that are not obvious, with their tradeoffs and constraints:
  why a lock must stay held across a save, why a check runs twice, or which
  browser behavior requires a workaround. Remove comments that narrate the next
  line.
- Give each detail one primary home. The README covers setup and limitations,
  [docs/api.md](docs/api.md) the contracts, [SECURITY.md](SECURITY.md) the
  threats and controls, and nearby comments the implementation decisions. Repeat
  a warning beside an action when the reader needs it there.
- Leave clear writing alone. There is no target for file length, comment count
  or the share of text removed.

[docs/development.md](docs/development.md) covers the code layout, every CI
check and how dependencies are updated.
