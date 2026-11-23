"""The ops shell scripts, tested where a decision can be isolated.

The gates are bash because that is what exists in a step pod, but one of their
decisions is pure — "is this xApp too young for its health to be judged?" — and
it is the one that decides whether an acting loop *restarts* a component. It
lives in `lib.sh` as `xapp_too_young` precisely so it can be exercised here,
without a cluster and without a clock.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "ops" / "scripts" / "lib.sh"


def _too_young(started: str, min_age: str) -> bool:
    """Ask the shell helper, exactly as verify-xapp.sh does."""
    script = f'. "{LIB}"\nif xapp_too_young "{started}" "{min_age}"; then echo yes; else echo no; fi'
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    ).stdout.strip()
    return out == "yes"


def _ago(seconds: int) -> str:
    return subprocess.run(
        ["date", "-u", "-d", f"-{seconds} seconds", "+%Y-%m-%dT%H:%M:%SZ"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_a_young_xapp_is_not_judged() -> None:
    """The whole point: a pod that cannot have flushed yet is not blamed."""
    assert _too_young(_ago(5), "180s")
    assert _too_young(_ago(60), "180s")
    assert _too_young(_ago(179), "180s")


def test_a_mature_xapp_is_judged() -> None:
    assert not _too_young(_ago(180), "180s")
    assert not _too_young(_ago(600), "180s")


def test_zero_disables_the_guard() -> None:
    """Escape hatch: judge immediately, as the gate did before this existed."""
    assert not _too_young(_ago(1), "0")


def test_an_unreadable_age_never_masks_a_fault() -> None:
    """A broken clock must fail towards judging, not towards silence.

    An empty or unparseable `startTime` parses to epoch 0, i.e. "ancient", so the
    health check runs and a genuinely broken xApp is still reported.
    """
    assert not _too_young("", "180s")
    assert not _too_young("not-a-timestamp", "180s")


def test_a_timestamp_in_the_future_is_not_young() -> None:
    """Clock skew between node and shell must not silence the gate either."""
    future = subprocess.run(
        ["date", "-u", "-d", "+1 hour", "+%Y-%m-%dT%H:%M:%SZ"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert not _too_young(future, "180s")


def test_the_gate_still_consults_the_helper() -> None:
    """The decision must stay wired into the gate, not just exist in lib.sh."""
    gate = (REPO / "ops" / "scripts" / "verify-xapp.sh").read_text(encoding="utf-8")
    assert 'xapp_too_young "$started" "$XAPP_HEALTH_MIN_AGE"' in gate
    # ... and it must answer a verdict that no remediation acts on.
    assert 'echo "$V_SKIPPED"' in gate
