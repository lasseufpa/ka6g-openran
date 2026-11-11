"""Thin subprocess wrapper.

Every command the runner executes goes through here so that:

* ``plan`` can print exactly what ``apply`` would run, with no side effects;
* ``--dry-run`` is a single flag rather than a condition sprinkled everywhere;
* failures carry the command line and its stderr instead of a bare exit code.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from typing import Mapping, Sequence

from .errors import StepError


@dataclass
class Runner:
    """Runs (or, in dry-run, only prints) commands."""

    dry_run: bool = False
    verbose: bool = True

    def _echo(self, argv: Sequence[str], *, note: str | None = None) -> None:
        prefix = "DRY-RUN " if self.dry_run else ""
        line = "$ " + " ".join(shlex.quote(a) for a in argv)
        if note:
            print(f"{prefix}# {note}", file=sys.stderr)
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
    ) -> subprocess.CompletedProcess[str] | None:
        if self.dry_run:
            self._echo(argv, note=note)
            return None

        if self.verbose and not quiet:
            self._echo(argv, note=note)

        merged_env = None
        if env:
            merged_env = {**os.environ, **{k: str(v) for k, v in env.items()}}

        try:
            result = subprocess.run(
                list(argv),
                check=False,
                capture_output=capture,
                text=True,
                env=merged_env,
                cwd=cwd,
            )
        except FileNotFoundError as exc:
            raise StepError(f"{argv[0]}: command not found") from exc

        if check and result.returncode != 0:
            detail = ""
            if capture and result.stderr:
                detail = f"\n{result.stderr.strip()}"
            raise StepError(
                f"command failed (exit {result.returncode}): "
                f"{' '.join(shlex.quote(a) for a in argv)}{detail}"
            )
        return result

    def capture(self, argv: Sequence[str], *, check: bool = True) -> str:
        """Run and return stdout, stripped.  Empty in dry-run mode."""
        result = self.run(argv, check=check, capture=True, quiet=True)
        if result is None:
            return ""
        return (result.stdout or "").strip()

    def ok(self, argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> bool:
        """True when the command succeeds.  Always False in dry-run mode."""
        result = self.run(argv, check=False, capture=True, quiet=True, env=env)
        return result is not None and result.returncode == 0
