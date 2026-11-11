"""Shared fixtures: the reference (ka6g) deployment and a two-radio variant."""

from __future__ import annotations

from typing import Any

import pytest

from runner import addressing, config

#: The extended resource every VF on this testbed is exposed as.
SRIOV_RESOURCE = "openshift.io/ocududpdkresource"
#: The NIC that carries the gNB fronthaul on the gNB machines.
RADIO_PF = "enp23s0f1np1"


def radio_hw(
    pf: str = RADIO_PF, vf_pci: str = "0000:17:06.1", **extra: Any
) -> dict[str, Any]:
    """The hardware fields one radio needs, to merge into a `radio:` block."""
    hw: dict[str, Any] = {
        "frontend": "oran",
        "pf": pf,
        "vf_pci": vf_pci,
        "sriov_resource": SRIOV_RESOURCE,
    }
    hw.update(extra)
    return hw


def vf(index: int, *, vlan: int, mac: str = "02:00:00:42:AC:11") -> dict[str, Any]:
    return {
        "index": index,
        "mac": mac,
        "vlan": vlan,
        "spoofchk": False,
        "trust": True,
        "mtu": 9216,
    }


def reference_config() -> dict[str, Any]:
    """Exactly the deployment documented in the top-level README."""
    return {
        "cluster": {
            "registry": "10.10.61.41:32000",
            "access_ip": "10.10.61.41",
            "argo_node": "ka6g-dev-wk01",
        },
        "nodes": {
            "ka6g-dev-wk00": {"cni_iface": "ens18"},
            "ka6g-dev-wk05": {
                "cni_iface": "eno1",
                "ptp_iface": RADIO_PF,
            },
        },
        "transport": {"enabled": True, "namespace": "tp-net", "node": "ka6g-dev-wk00"},
        "cores": [{"id": "core1", "namespace": "core", "node": "ka6g-dev-wk00"}],
        "gnbs": [
            {
                "id": "gnb1",
                "namespace": "ran",
                "node": "ka6g-dev-wk05",
                "core": "core1",
                "radio": {
                    "plmn": "00101",
                    "tac": 1,
                    "gnb_id": 411,
                    "pci": 1,
                    "slices": [1, 2, 3],
                    **radio_hw(ru_mac="e8:c7:4f:25:83:b5"),
                },
            }
        ],
        "xapps": ["kpm", "ccc"],
        "argo": {"enabled": True, "cron": False},
    }


def two_radio_config() -> dict[str, Any]:
    cfg = reference_config()
    cfg["nodes"]["ka6g-dev-wk06"] = {"cni_iface": "eno1"}
    cfg["cores"].append({"id": "core2", "namespace": "core-2", "node": "ka6g-dev-wk00"})
    cfg["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "ka6g-dev-wk06",
            "core": "core2",
            "radio": {
                "plmn": "00102",
                "tac": 2,
                "gnb_id": 412,
                "pci": 2,
                "slices": [1],
                **radio_hw(vf_pci="0000:17:06.2"),
            },
        }
    )
    return cfg


def shared_core_config() -> dict[str, Any]:
    """Two radios pointing at the same core.

    gnb1 announces SSTs 1/2/3, gnb2 announces 3/4, so the core must serve the
    union (1/2/3/4) while each radio keeps its own emulated-access addressing.
    """
    cfg = reference_config()
    cfg["nodes"]["ka6g-dev-wk06"] = {"cni_iface": "eno1"}
    cfg["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "ka6g-dev-wk06",
            "core": "core1",  # same core as gnb1
            "radio": {
                "plmn": "00101",
                "tac": 1,
                "gnb_id": 412,
                "pci": 2,
                "slices": [3, 4],
                **radio_hw(vf_pci="0000:17:06.2"),
            },
        }
    )
    return cfg


def mixed_core_config() -> dict[str, Any]:
    """Both topologies at once: a shared core and a dedicated core.

    gnb1 + gnb2 share ``core1``; gnb3 has its own ``core2``.  This is the case
    that catches an implementation which special-cases either shape (e.g. "one
    core per radio" or "exactly one core").
    """
    cfg = reference_config()
    cfg["cores"].append({"id": "core2", "namespace": "core-2", "node": "ka6g-dev-wk00"})
    for node in ("ka6g-dev-wk06", "ka6g-dev-wk07"):
        cfg["nodes"][node] = {"cni_iface": "eno1"}
    cfg["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "ka6g-dev-wk06",
            "core": "core1",  # shares core1 with gnb1
            "radio": {
                "plmn": "00101",
                "tac": 1,
                "gnb_id": 412,
                "pci": 2,
                **radio_hw(vf_pci="0000:17:06.2"),
            },
        }
    )
    cfg["gnbs"].append(
        {
            "id": "gnb3",
            "namespace": "ran-3",
            "node": "ka6g-dev-wk07",
            "core": "core2",  # its own core
            "radio": {
                "plmn": "00102",
                "tac": 2,
                "gnb_id": 413,
                "pci": 3,
                **radio_hw(vf_pci="0000:17:06.3"),
            },
        }
    )
    return cfg


@pytest.fixture()
def mixed_core_plan() -> addressing.AddressPlan:
    return addressing.build(config.parse(mixed_core_config()))


@pytest.fixture()
def shared_core_plan() -> addressing.AddressPlan:
    return addressing.build(config.parse(shared_core_config()))


@pytest.fixture()
def reference_plan() -> addressing.AddressPlan:
    return addressing.build(config.parse(reference_config()))


@pytest.fixture()
def two_radio_plan() -> addressing.AddressPlan:
    return addressing.build(config.parse(two_radio_config()))
