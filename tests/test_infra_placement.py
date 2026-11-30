"""`infra/placement.py`: when the placement patch must NOT run.

Both guards come from the live lab run:

* with ``nodes: []`` no label is ever written, so a nodeSelector would make every
  pod unschedulable -- it must be skipped, not applied with an empty label set;
* when the allowed nodes cover the whole cluster the taint already placed the
  pods, and patching forces a full rollout of every workload for nothing (it
  restarted all eleven RIC deployments on a single-node cluster).
"""

from __future__ import annotations

import json

from infra import placement


class FakeSh:
    """Minimal stand-in for `Runner` that records argv."""

    dry_run = False
    verbose = False

    def __init__(
        self,
        workloads: list[dict] | None = None,
        nodes: list[dict] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self._workloads = workloads or []
        self._nodes = nodes or []

    def run(self, argv, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append(list(argv))

    def capture(self, argv, **kwargs) -> str:  # noqa: ANN001, ANN003
        self.calls.append(list(argv))
        if "nodes" in argv:
            return json.dumps({"items": self._nodes})
        if "get" in argv and "json" in argv:
            return json.dumps({"items": self._workloads})
        return ""


def node(name: str, taints: tuple[str, ...] = ()) -> dict:
    """A node object as `kubectl get nodes -o json` prints it."""
    spec = {"taints": [{"key": key, "effect": "NoSchedule"} for key in taints]}
    return {"metadata": {"name": name}, "spec": spec if taints else {}}


class Nodes:
    """Stands in for `Infra` -- placement only ever reads `nodes`."""

    def __init__(self, *names: str) -> None:
        self.nodes = {name: name for name in names}


def desired(nodes: list[str], all_nodes: list[str], namespaces=("ns",)) -> dict:
    return {
        "components": {
            "c": {
                "label": "ka6g.io/c",
                "value": "true",
                "nodes": nodes,
                "namespaces": list(namespaces),
            }
        },
        "allNodes": all_nodes,
    }


def deployment(name: str = "d1", selector: dict | None = None) -> dict:
    return {
        "kind": "Deployment",
        "metadata": {"name": name},
        "spec": {"template": {"spec": {"nodeSelector": selector or {}}}},
    }


def test_no_nodes_means_no_patch() -> None:
    sh = FakeSh([deployment()])
    placement.patch_workloads(sh, desired([], ["n1", "n2"]), "c")
    assert sh.calls == []


def test_every_node_allowed_means_no_patch() -> None:
    sh = FakeSh([deployment()])
    placement.patch_workloads(sh, desired(["n1"], ["n1"]), "c")
    assert sh.calls == []


def test_subset_of_nodes_is_patched() -> None:
    sh = FakeSh([deployment(selector={"existing": "keep"})])
    placement.patch_workloads(sh, desired(["n1"], ["n1", "n2"]), "c")

    patches = [call for call in sh.calls if "patch" in call]
    assert len(patches) == 1
    payload = json.loads(patches[0][patches[0].index("-p") + 1])
    # The existing selector is merged, not replaced.
    assert payload["spec"]["template"]["spec"]["nodeSelector"] == {
        "existing": "keep",
        "ka6g.io/c": "true",
    }


def test_cronjob_patch_targets_the_job_template() -> None:
    cronjob = {
        "kind": "CronJob",
        "metadata": {"name": "cj"},
        "spec": {"jobTemplate": {"spec": {"template": {"spec": {}}}}},
    }
    sh = FakeSh([cronjob])
    placement.patch_workloads(sh, desired(["n1"], ["n1", "n2"]), "c")

    patch = [call for call in sh.calls if "patch" in call][0]
    payload = json.loads(patch[patch.index("-p") + 1])
    assert payload["spec"]["jobTemplate"]["spec"]["template"]["spec"]["nodeSelector"] == {
        "ka6g.io/c": "true"
    }


def test_begin_taints_only_the_other_nodes() -> None:
    sh = FakeSh()

    class Node:
        def __init__(self, name: str) -> None:
            self.name = name

    class Infra:
        nodes = {"n1": Node("n1"), "n2": Node("n2")}

    tainted = placement.begin(sh, Infra(), desired(["n1"], ["n1", "n2"]), "c")
    assert tainted == ["n2"]
    assert any("taint" in call and "n2" in call for call in sh.calls)
    assert not any("taint" in call and "n1" in call for call in sh.calls)


def test_begin_does_not_taint_when_unconstrained() -> None:
    sh = FakeSh()

    class Node:
        def __init__(self, name: str) -> None:
            self.name = name

    class Infra:
        nodes = {"n1": Node("n1")}

    assert placement.begin(sh, Infra(), desired([], ["n1"]), "c") == []
    assert [call for call in sh.calls if "taint" in call] == []


def test_begin_clears_the_taint_an_interrupted_run_left_behind() -> None:
    """`end()` only undoes what its own `begin()` added.

    A run that never reached its `finally` (Ctrl-C, the step timeout, a closed
    terminal) leaves the taint on every node, and the next install's own Job
    then reports `0/3 nodes are available: 3 node(s) had untolerated taint(s)`
    -- which reads like a broken scheduler.  `begin()` must converge.
    """
    sh = FakeSh(
        nodes=[
            node("n1", ("ka6g.io/install-target",)),
            node("n2", ("kubernetes.io/unreachable", "ka6g.io/install-target")),
        ]
    )

    tainted = placement.begin(sh, Nodes("n1", "n2"), desired(["n1"], ["n1", "n2"]), "c")

    taints = [call for call in sh.calls if call[:3] == ["kubectl", "taint", "node"]]
    removals = [call[3] for call in taints if call[4].endswith("-")]
    adds = [call[3] for call in taints if call[4].endswith(":NoSchedule")]

    # The stale taint on n1 (the node this component is allowed to use) is what
    # made the pods unschedulable, so it has to go -- including the foreign key
    # next to it, which must be left alone.
    assert removals == ["n1", "n2"]
    assert adds == ["n2"]
    assert tainted == ["n2"]
    # Clearing happens before the funnel is rebuilt, never after.
    assert sh.calls.index(["kubectl", "taint", "node", "n1", "ka6g.io/install-target-"]) < sh.calls.index(
        ["kubectl", "taint", "node", "n2", "ka6g.io/install-target=:NoSchedule", "--overwrite"]
    )


def test_clear_taints_is_a_no_op_on_a_clean_cluster() -> None:
    sh = FakeSh(nodes=[node("n1", ("kubernetes.io/unreachable",))])

    assert placement.clear_taints(sh, Nodes("n1")) == []
    assert [call for call in sh.calls if "taint" in call] == []
