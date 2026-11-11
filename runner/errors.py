"""Exceptions with user-facing messages."""

from __future__ import annotations


class ConfigError(Exception):
    """The testbed description is invalid.

    Messages must name the offending key path and what was expected, e.g.
    ``gnbs[1].core: 'core9' does not match any cores[].id``.  They are printed
    verbatim and the process exits non-zero *before* touching the cluster.
    """


class RenderError(Exception):
    """A chart value tree could not be produced from the config."""


class StepError(Exception):
    """A deployment step failed."""
