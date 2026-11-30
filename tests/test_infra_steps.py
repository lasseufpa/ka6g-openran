"""`infra/steps.py`: the two ordering bugs found on the live lab cluster.

Both were found *after* an install that reported success:

* the A1 policy type was created by ``near-rt-ric/install.sh`` **before** the
  placement rollout, and the rollout recreates ``statefulset-ricplt-dbaas-server``,
  which keeps the policy types in its container filesystem (no volume at all), so
  the RIC ended up advertising ``[]`` while the Job log said
  ``Installed ... as policy type 20008``;
* an interrupted ``non_rt_ric`` leaves the flavour copied into ``it-dep`` and both
  patches applied, and the next run then refuses to start
  (``temporary override target already exists``).

Also pinned here: every step must describe itself, because a silent step is what
made those two failures hard to see in the first place.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from infra import config, steps
from infra.config import Infra
from infra.errors import StepError
from infra.render import render_all
from infra.sh import Runner

CLUSTERS = Path(__file__).parent.parent / "infra" / "clusters"


@pytest.fixture(scope="module")
def lab() -> Infra:
    return config.load(CLUSTERS / "ka6g-lab.yaml")


class FakeSh(Runner):
    """A Runner whose `run`/`ok`/`capture` record argv instead of executing."""

    def __init__(self, capture_output: str = "") -> None:  # noqa: D107
        super().__init__(dry_run=False, verbose=False)
        self.calls: list[list[str]] = []
        self._capture_output = capture_output

    def run(self, argv, **kwargs):  # noqa: ANN001, ANN003, D102
        self.calls.append(list(argv))
        return None

    def ok(self, argv, **kwargs) -> bool:  # noqa: ANN001, ANN003, D102
        self.calls.append(list(argv))
        return False

    def capture(self, argv, **kwargs) -> str:  # noqa: ANN001, ANN003, D102
        self.calls.append(list(argv))
        return self._capture_output


def _paths(infra: Infra) -> steps.Paths:
    return steps.make_paths(infra, None)


def _plan(infra: Infra) -> steps.InstallPlan:
    desired = render_all(infra).generated["placement/desired.json"]
    return steps.build_install(infra, desired, _paths(infra))


def _step(infra: Infra, name: str) -> steps.Step:
    plan = _plan(infra)
    return next(step for step in plan.steps if step.name == name)


def _quiet_placement(monkeypatch, seen: list[str], *, on_commands=None) -> None:
    monkeypatch.setattr(steps.placement, "begin", lambda *a, **k: [])
    monkeypatch.setattr(steps.placement, "end", lambda *a, **k: None)
    monkeypatch.setattr(
        steps.placement, "patch_workloads", lambda *a, **k: seen.append("patch")
    )
    monkeypatch.setattr(
        steps, "run_commands", on_commands or (lambda *a, **k: seen.append("commands"))
    )


def test_every_step_explains_itself(lab: Infra) -> None:
    """A new step must not be able to appear without a one-line description."""
    plan = _plan(lab)
    missing = [s.name for s in plan.steps if s.name not in steps.STEP_DETAILS]
    assert missing == [], f"steps with no STEP_DETAILS entry: {missing}"


def test_failure_hint_falls_back_to_the_readme() -> None:
    assert steps.STEP_HINTS.get("bootstrap", steps.DEFAULT_HINT) == steps.DEFAULT_HINT
    assert "troubleshooting" in steps.DEFAULT_HINT.lower()


def test_near_rt_ric_reapplies_the_policy_type_after_the_placement_patch(
    lab: Infra, monkeypatch
) -> None:
    seen: list[str] = []
    _quiet_placement(monkeypatch, seen)
    monkeypatch.setattr(
        steps, "_reapply_a1_policy_types", lambda *a, **k: seen.append("policy-types")
    )

    step = _step(lab, "near_rt_ric")
    step.action(FakeSh(), step)

    # The order is the point: patching first is what wipes the policy type.
    assert seen == ["commands", "patch", "policy-types"]


def test_other_components_do_not_touch_the_policy_type(lab: Infra, monkeypatch) -> None:
    seen: list[str] = []
    _quiet_placement(monkeypatch, seen)
    monkeypatch.setattr(
        steps, "_reapply_a1_policy_types", lambda *a, **k: seen.append("policy-types")
    )
    monkeypatch.setattr(steps, "_reset_non_rt_ric_worktree", lambda *a, **k: None)
    monkeypatch.setattr(steps, "_onap_is_deployed", lambda *a, **k: True)

    step = _step(lab, "non_rt_ric")
    step.action(FakeSh(), step)

    assert "policy-types" not in seen


def test_non_rt_ric_resets_the_worktree_before_running_and_on_failure(
    lab: Infra, monkeypatch
) -> None:
    events: list[str] = []

    def boom(*a, **k):  # noqa: ANN002, ANN003
        events.append("commands")
        raise StepError("boom")

    _quiet_placement(monkeypatch, events, on_commands=boom)
    monkeypatch.setattr(
        steps, "_reset_non_rt_ric_worktree", lambda *a, **k: events.append("reset")
    )
    monkeypatch.setattr(steps, "_onap_is_deployed", lambda *a, **k: True)

    step = _step(lab, "non_rt_ric")
    with pytest.raises(StepError):
        step.action(FakeSh(), step)

    assert events == ["reset", "commands", "reset"]


def test_reset_is_a_no_op_when_there_is_no_checkout(tmp_path, monkeypatch) -> None:
    """The reset must never fail, and must not run git on a tree that is absent."""
    sh = FakeSh()
    monkeypatch.setattr(steps, "RICS", tmp_path)
    steps._reset_non_rt_ric_worktree(sh)
    assert sh.calls == []


def test_policy_manifest_is_shipped_with_the_repo() -> None:
    """`_reapply_a1_policy_types` silently does nothing if this file moves."""
    assert steps.POLICY_MANIFEST.is_file(), steps.POLICY_MANIFEST
    assert steps.POLICY_JOB == "ka6g-a1-policy-types"


def test_onap_retry_when_the_strimzi_race_swallows_the_onap_half(
    lab: Infra, monkeypatch
) -> None:
    """A fresh install must not end up with nonrtric+SMO and no ONAP."""
    runs: list[int] = []
    _quiet_placement(monkeypatch, [], on_commands=lambda *a, **k: runs.append(1))
    monkeypatch.setattr(steps, "_reset_non_rt_ric_worktree", lambda *a, **k: None)

    # First attempt: no Kafka CR (the race). After the retry: deployed.
    answers = iter([False, True])
    monkeypatch.setattr(steps, "_onap_is_deployed", lambda *a, **k: next(answers))

    step = _step(lab, "non_rt_ric")
    step.action(FakeSh(), step)

    assert len(runs) == 2, "install.sh should have been retried exactly once"


def test_onap_still_missing_after_the_retry_is_a_loud_failure(
    lab: Infra, monkeypatch
) -> None:
    _quiet_placement(monkeypatch, [], on_commands=lambda *a, **k: None)
    monkeypatch.setattr(steps, "_reset_non_rt_ric_worktree", lambda *a, **k: None)
    monkeypatch.setattr(steps, "_onap_is_deployed", lambda *a, **k: False)

    step = _step(lab, "non_rt_ric")
    with pytest.raises(StepError, match="without its ONAP half"):
        step.action(FakeSh(), step)


def test_the_placement_step_clears_stale_taints_before_labelling(
    lab: Infra, monkeypatch
) -> None:
    """A taint left by a killed run must be gone before anything is scheduled."""
    seen: list[str] = []
    monkeypatch.setattr(
        steps.placement, "clear_taints", lambda *a, **k: seen.append("clear")
    )
    monkeypatch.setattr(
        steps.placement, "apply_labels", lambda *a, **k: seen.append("labels")
    )

    step = _step(lab, "placement")
    step.action(FakeSh(), step)

    assert seen == ["clear", "labels"]


class WaitFailsSh(FakeSh):
    """A Runner whose `kubectl wait` fails and whose capture answers the pod query."""

    def __init__(self, message: str) -> None:  # noqa: D107
        super().__init__(capture_output=message)
        self.timeouts: list[float | None] = []

    def run(self, argv, **kwargs):  # noqa: ANN001, ANN003, D102
        self.calls.append(list(argv))
        if "wait" in argv:
            self.timeouts.append(kwargs.get("timeout"))
            raise StepError("command failed (exit 1): kubectl wait")
        return None


def test_the_policy_type_wait_cannot_hang_forever() -> None:
    """`kubectl wait --timeout=10m` is not a bound when the watch is refused.

    Measured on the lab cluster: after the API server started answering
    `cannot watch resource "jobs"`, the wait was still blocked 9 minutes past the
    deadline it had been given.  The parent has to enforce its own.
    """
    sh = WaitFailsSh("")

    with pytest.raises(StepError):
        steps._reapply_a1_policy_types(sh)

    assert sh.timeouts == [steps.POLICY_JOB_DEADLINE]
    assert steps.POLICY_JOB_DEADLINE > 10 * 60, "must outlast kubectl's own deadline"


def test_the_policy_type_failure_says_why_the_pod_never_ran() -> None:
    """The bare kubectl error names no cause; the scheduler does."""
    unschedulable = (
        "0/3 nodes are available: 3 node(s) had untolerated taint(s)."
    )
    sh = WaitFailsSh(unschedulable)

    with pytest.raises(StepError) as excinfo:
        steps._reapply_a1_policy_types(sh)

    message = str(excinfo.value)
    assert "untolerated taint" in message
    assert steps.placement.TAINT_KEY in message


def test_a_command_that_outlives_its_deadline_is_killed_and_reported() -> None:
    """The parent enforces the deadline; the child is not trusted to honour one."""
    runner = Runner(dry_run=False, verbose=False)

    with pytest.raises(StepError, match="still running after"):
        runner.run(["sleep", "10"], timeout=0.3)
