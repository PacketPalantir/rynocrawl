"""The two errors a tool reports to the model: ToolError for any failure, and NoAnswer
for a request the service had and never answered."""

from __future__ import annotations


class ToolError(Exception):
    """A failure to report to the model as the tool's result, with isError set."""


class NoAnswer(ToolError):
    """The request reached the service, which never answered it, so it may have acted on it."""
