"""`status` must not confuse "no cron" with "no `suspend` key".

``kubectl -o jsonpath={.spec.suspend}`` returns an empty string when the field is
unset, and Argo leaves it out for a CronWorkflow that is running normally.  Read
that way, a healthy loop was reported as "not installed" — the one line an
operator looks at to decide whether the testbed is checking itself.
"""

from __future__ import annotations

import json

from runner import status


class _Stub:
    """The only thing `cron_state` needs from a Runner: capture()."""

    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.calls: list[list[str]] = []

    def capture(self, argv, **kwargs):  # noqa: ANN001 - tiny test double
        self.calls.append(list(argv))
        return self.payload


def _cron_document(**spec) -> str:
    return json.dumps(
        {
            "metadata": {"name": "ka6g-reconcile"},
            "spec": {"schedules": ["*/15 * * * *"], **spec},
            "status": {"lastScheduleTime": "2026-11-10T19:30:00Z"},
        }
    )


def test_unset_suspend_means_active() -> None:
    state = status.cron_state(_Stub(_cron_document()))
    assert state is not None
    assert state.suspended is False
    assert state.schedule == "*/15 * * * *"
    assert state.last_schedule == "2026-11-10 19:30:00"


def test_suspended_is_reported_as_such() -> None:
    state = status.cron_state(_Stub(_cron_document(suspend=True)))
    assert state is not None and state.suspended is True


def test_missing_cronworkflow_is_none() -> None:
    assert status.cron_state(_Stub("")) is None


def test_v3_style_single_schedule_is_still_read() -> None:
    """Older manifests (and any hand-edited object) use `schedule`, not `schedules`."""
    payload = json.dumps({"spec": {"schedule": "*/10 * * * *"}, "status": {}})
    state = status.cron_state(_Stub(payload))
    assert state is not None and state.schedule == "*/10 * * * *"
