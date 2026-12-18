"""``destroy-all``: the teardown built from the CLUSTER, not from a config file.

``destroy`` is scoped to a config, which stops being true as soon as that file
is edited (or a different scenario is applied): the objects that are live were
named by the file as it was when they were created.  ``destroy-all`` therefore
reads what is deployed back out of the cluster (``runner.discover``) and removes
that.

The tests pin the two halves: the inventory has to recognise the runner's own
objects by chart family, label and NAD name, and the plan has to remove all of
them in the reverse of the deploy order.
"""

from __future__ import annotations

import json
from pathlib import Path

from runner import discover
from runner.steps import build_destroy_all


class _StubRunner:
    """A Runner whose only job is answering the discovery queries."""

    def __init__(self, answers: dict[str, str]) -> None:
        self.answers = answers
        self.asked: list[list[str]] = []

    def capture(self, argv, *, check: bool = True) -> str:  # noqa: ARG002
        self.asked.append(list(argv))
        for key, value in self.answers.items():
            if key in " ".join(argv):
                return value
        return ""


def _sample_inventory() -> discover.Inventory:
    """A full scenario: split gNB + transport + sim fleet + xApp + rApp + NORI."""
    return discover.Inventory(
        releases=(
            discover.Release("hw-python", "ricxapp", "hw-python", "xapp"),
            discover.Release("gnb1-cu-cp", "ran", "ocudu-cu-cp", "gnb"),
            discover.Release("gnb1-cu-up", "ran", "ocudu-cu-up", "gnb"),
            discover.Release("gnb1-du", "ran", "ocudu-du", "gnb"),
            discover.Release("ptp-ka6g-dev-wk05", "linuxptp", "linuxptp", "ptp"),
            discover.Release("ueransim-core1", "sim", "ka6g-ueransim", "sim"),
            discover.Release("ueransim-core1", "sim-direct", "ka6g-ueransim", "sim"),
            discover.Release("open5gs", "core", "open5gs", "core"),
            discover.Release("mininet", "tp-net", "mininet", "transport"),
            discover.Release("onos", "tp-net", "onos", "transport"),
        ),
        labelled=(
            discover.Labelled("Deployment", "ran", "nori"),
            discover.Labelled("ConfigMap", "ran", "nic-prep-wk05-enp23s0f1np1"),
            discover.Labelled("DaemonSet", "ran", "nic-prep-wk05-enp23s0f1np1"),
        ),
        nads=(("ran", "ocudu-gnb-n2"), ("ran", "ocudu-gnb-n3")),
        rapps=(discover.Rapp("rapp-slicing", ("instance-1",)),),
    )


def _names(deploy) -> list[str]:
    return [step.name for step in deploy.steps]


def _plan(found: discover.Inventory | None = None):
    """The teardown of the sample inventory, with the endpoints it needs."""
    return build_destroy_all(
        found if found is not None else _sample_inventory(),
        rappmanager_url="http://rappm:31292",
        config_path=Path("raissa_scenario.yaml"),
    )


# --------------------------------------------------------------------------- #
# the inventory: recognising the runner's own objects
# --------------------------------------------------------------------------- #


def test_only_the_runner_chart_families_are_claimed() -> None:
    rows = [
        {"name": "ocudu-gnb", "namespace": "ran", "chart": "ocudu-gnb-3.15.0"},
        {"name": "gnb1-du", "namespace": "ran", "chart": "ocudu-du-1.14.0"},
        {"name": "hw-python", "namespace": "ricxapp", "chart": "hw-python-1.0.0"},
        {"name": "open5gs", "namespace": "core", "chart": "open5gs-0.1.0"},
        # not the runner's: another xApp, and the platform itself
        {
            "name": "s2r-slice-xapp",
            "namespace": "ricxapp",
            "chart": "s2r-slice-xapp-1.0.0",
        },
        {"name": "argo-workflows", "namespace": "argo", "chart": "argo-workflows-2.0.5"},
        {"name": "influxdb2", "namespace": "database", "chart": "influxdb2-2.1.2"},
    ]
    found = discover.releases(_StubRunner({"helm list": json.dumps(rows)}))

    assert {(release.name, release.family) for release in found} == {
        ("ocudu-gnb", "gnb"),
        ("gnb1-du", "gnb"),
        ("hw-python", "xapp"),
        ("open5gs", "core"),
    }


def test_the_labelled_objects_are_the_ones_the_runner_applied_itself() -> None:
    document = {
        "items": [
            {"kind": "Deployment", "metadata": {"namespace": "ran", "name": "nori"}},
            {"kind": "DaemonSet", "metadata": {"namespace": "ran", "name": "nic-prep-x"}},
        ]
    }
    found = discover.labelled(_StubRunner({"get deployments": json.dumps(document)}))
    assert [(item.kind, item.name) for item in found] == [
        ("Deployment", "nori"),
        ("DaemonSet", "nic-prep-x"),
    ]


def test_a_foreign_rapp_is_never_claimed() -> None:
    rows = [
        {"name": "rapp-slicing", "rappInstances": {"iid-1": {}}},
        {"name": "rapp-hello-world", "rappInstances": {"iid-2": {}}},
    ]
    found = discover.rapps(_StubRunner({"curl": json.dumps(rows)}), "http://rappm:31292")
    assert [rapp.name for rapp in found] == ["rapp-slicing"]
    assert found[0].instances == ("iid-1",)


def test_no_rappmanager_endpoint_means_no_rapp_claim() -> None:
    assert discover.rapps(_StubRunner({}), None) == ()


# --------------------------------------------------------------------------- #
# the plan
# --------------------------------------------------------------------------- #


def test_the_whole_inventory_is_removed_in_the_reverse_of_the_deploy_order() -> None:
    names = _names(_plan())

    assert names[0] == "argo"  # the loop must not re-apply what follows
    assert names[1:] == [
        "rapp-rapp-slicing",
        "xapp-hw-python",
        "deployment-nori",
        "o1",
        "gnb-gnb1-du",
        "gnb-gnb1-cu-up",
        "gnb-gnb1-cu-cp",
        "gnb-nads",
        "ptp-ptp-ka6g-dev-wk05",
        "daemonset-nic-prep-wk05-enp23s0f1np1",
        "sim-ueransim-core1",
        "core-open5gs",
        "transport-mininet",
        "transport-onos",
    ]


def test_a_split_gnb_is_removed_last_function_first() -> None:
    """cu-cp -> cu-up -> du on the way up, so du -> cu-up -> cu-cp on the way down."""
    names = _names(_plan())
    assert (
        names.index("gnb-gnb1-du")
        < names.index("gnb-gnb1-cu-up")
        < names.index("gnb-gnb1-cu-cp")
    )


def test_the_transport_removes_mininet_before_onos() -> None:
    names = _names(_plan())
    assert names.index("transport-mininet") < names.index("transport-onos")


def test_a_monolithic_gnb_is_just_one_step() -> None:
    found = discover.Inventory(
        releases=(discover.Release("ocudu-gnb", "ran", "ocudu-gnb", "gnb"),)
    )
    names = _names(build_destroy_all(found))
    assert [name for name in names if name.startswith("gnb")] == ["gnb-ocudu-gnb"]
    assert "gnb-nads" not in names  # nothing found -> nothing invented


def test_the_nic_configmap_and_daemonset_are_one_step() -> None:
    """They share a name and one `kubectl delete daemonset,configmap` takes both."""
    names = _names(_plan())
    assert names.count("daemonset-nic-prep-wk05-enp23s0f1np1") == 1


def test_the_gnb_nads_are_deleted_in_one_call() -> None:
    deploy = _plan()
    step = next(step for step in deploy.steps if step.name == "gnb-nads")
    assert len(step.commands) == 1
    argv = step.commands[0].argv
    assert "network-attachment-definitions" in argv
    assert "ocudu-gnb-n2" in argv and "ocudu-gnb-n3" in argv
    assert "--ignore-not-found" in argv


def test_the_rapp_removal_carries_the_instance_id_found_in_the_cluster() -> None:
    deploy = _plan()
    step = next(step for step in deploy.steps if step.name == "rapp-rapp-slicing")
    assert len(step.commands) == 1
    assert step.commands[0].argv[-1] == "instance-1"  # the instance to undeploy
    assert "http://rappm:31292" in step.commands[0].argv
    assert step.commands[0].ignore_failure


def test_the_o1_step_removes_everything_the_runner_owns() -> None:
    deploy = _plan()
    step = next(step for step in deploy.steps if step.name == "o1")
    assert step.commands[0].argv[-2:] == ("deregister", "--all")
    assert step.commands[0].ignore_failure


def test_an_empty_cluster_still_gets_a_safe_plan() -> None:
    """Nothing found: the argo step and the O1 sweep are still emitted, and
    both tolerate a cluster that has neither."""
    names = _names(_plan(discover.Inventory()))
    assert names == ["argo", "o1"]


def test_every_teardown_command_tolerates_an_absent_object() -> None:
    deploy = _plan()
    for step in deploy.steps:
        for command in step.commands:
            tolerant = command.ignore_failure or "--ignore-not-found" in command.argv
            # The Argo script passes --ignore-not-found to every delete it
            # runs and exits 0, so its own failure is a real one and should
            # stop the run (it is also the step that stops the loop).
            if step.name == "argo":
                continue
            assert tolerant, f"{step.name}: {command.argv}"


def test_the_cli_exposes_destroy_all() -> None:
    from runner.cli import build_parser

    args = build_parser().parse_args(["destroy-all", "--yes"])
    assert args.command == "destroy-all"
    assert args.yes is True
