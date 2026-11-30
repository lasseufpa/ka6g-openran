"""The three failure modes, kept apart because each names a different owner.

``ConfigError``  the cluster description is wrong (the user fixes the YAML);
``RenderError``  an artifact could not be produced (the installer is wrong);
``StepError``    a command failed (the cluster or the network is wrong).

``main()`` maps the first to exit code 2 (nothing was touched) and the other
two to exit code 1 (something was touched, or should have been).
"""

from __future__ import annotations


class InfraError(Exception):
    """Base class so callers can catch "anything this package raises"."""


class ConfigError(InfraError):
    """The cluster description is invalid; nothing has been executed."""


class RenderError(InfraError):
    """An artifact could not be rendered from a valid config."""


class StepError(InfraError):
    """A command failed, or a safety interlock refused to run one."""
