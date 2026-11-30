"""Thin subprocess wrapper, with a per-cluster environment baked in.

Same contract as ``runner/sh.py`` (plan prints, apply runs, dry-run is one
flag), plus one difference that matters for this package: the installer must
never inherit the operator's ambient cluster or Helm settings.  ``base_env`` is
merged into *every* command, so ``KUBECONFIG`` and the ``HELM_REPOSITORY_*`` /
``HELM_CACHE_HOME`` paths stay inside ``infra/generated/<cluster>/`` even if
someone exports ``KUBECONFIG`` in their shell.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from .errors import StepError


@dataclass
class Runner:
    """Runs (or, in dry-run, only prints) commands."""

    dry_run: bool = False
    verbose: bool = True
    #: Applied to every command after ``os.environ`` and before the call's own
    #: ``env``.  This is where the kubeconfig / helm scoping lives.
    base_env: Mapping[str, str] = field(default_factory=dict)

    def scoped(self, extra: Mapping[str, str]) -> Runner:
        """A copy with additional environment (used to layer step-specific vars)."""
        return Runner(
            dry_run=self.dry_run,
            verbose=self.verbose,
            base_env={**self.base_env, **{k: str(v) for k, v in extra.items()}},
        )

    def _echo(self, argv: Sequence[str], *, note: str | None = None) -> None:
        prefix = "DRY-RUN " if self.dry_run else ""
        line = "$ " + " ".join(shlex.quote(a) for a in argv)
        if note:
            print(f"{prefix}-> {note}", file=sys.stderr)
            # Without --verbose the raw command line is noise for a command that
            # has a note; the note alone is what makes the log readable while a
            # long step runs.
            if not self.verbose:
                return
        print(prefix + line, file=sys.stderr)

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        capture: bool = False,
        note: str | None = None,
        quiet: bool = False,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str] | None:
        """Run one command.

        ``timeout`` is a wall-clock bound enforced by the parent, and it is not
        redundant with the ``--timeout`` some tools take themselves: measured on
        the lab cluster, ``kubectl wait --timeout=10m`` was still blocked after
        20 minutes once the API server started refusing its watch
        (``cannot watch resource "jobs"``).  The child retried the watch
        forever and never honoured its own deadline.
        """
        if self.dry_run:
            if not quiet:
                self._echo(argv, note=note)
            return None

        if not quiet and (self.verbose or note):
            self._echo(argv, note=note)

        merged_env = None
        if self.base_env or env:
            merged_env = {
                **os.environ,
                **{k: str(v) for k, v in self.base_env.items()},
                **{k: str(v) for k, v in (env or {}).items()},
            }

        try:
            result = subprocess.run(
                list(argv),
                check=False,
                capture_output=capture,
                text=True,
                env=merged_env,
                cwd=cwd,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise StepError(f"{argv[0]}: command not found") from exc
        except subprocess.TimeoutExpired as exc:
            minutes = f"{timeout / 60:.0f} min" if timeout else "the deadline"
            raise StepError(
                f"still running after {minutes}, killed: "
                f"{' '.join(shlex.quote(a) for a in argv)}"
            ) from exc

        if check and result.returncode != 0:
            detail = ""
            if capture and result.stderr:
                detail = f"\n{result.stderr.strip()}"
            raise StepError(
                f"command failed (exit {result.returncode}): "
                f"{' '.join(shlex.quote(a) for a in argv)}{detail}"
            )
        return result

    def run_input(
        self,
        argv: Sequence[str],
        text: str,
        *,
        check: bool = True,
        note: str | None = None,
    ) -> None:
        """Run a command with ``text`` on stdin (``kubectl apply -f -``)."""
        if self.dry_run:
            self._echo(argv, note=note)
            return
        if self.verbose:
            self._echo(argv, note=note)

        merged = None
        if self.base_env:
            merged = {**os.environ, **{k: str(v) for k, v in self.base_env.items()}}
        try:
            result = subprocess.run(
                list(argv), input=text, text=True, capture_output=True, env=merged
            )
        except FileNotFoundError as exc:
            raise StepError(f"{argv[0]}: command not found") from exc
        if check and result.returncode != 0:
            raise StepError(
                f"command failed (exit {result.returncode}): "
                f"{' '.join(shlex.quote(a) for a in argv)}\n{(result.stderr or '').strip()}"
            )

    def capture(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
    ) -> str:
        """Run and return stdout, stripped.  Empty in dry-run mode."""
        result = self.run(argv, check=check, capture=True, quiet=True, env=env, cwd=cwd)
        if result is None:
            return ""
        return (result.stdout or "").strip()

    def ok(self, argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> bool:
        """True when the command succeeds.  Always False in dry-run mode."""
        result = self.run(argv, check=False, capture=True, quiet=True, env=env)
        return result is not None and result.returncode == 0
