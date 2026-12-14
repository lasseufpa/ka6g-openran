"""Shared fixtures: the reference (ka6g) deployment and a two-radio variant."""

from __future__ import annotations

from typing import Any

import pytest

from runner import addressing, config

#: The extended resource every VF on this testbed is exposed as.
SRIOV_RESOURCE = "openshift.io/ocududpdkresource"
#: The NIC that carries the gNB fronthaul on the gNB machines.
RADIO_PF = "ens1f0"

#: Pinned source refs used by the reference scenario's OCUDU build.
OCUDU_TAG = "release_26_10"
O1_ADAPTER_COMMIT = "3d2ab11ab292ea2bb28732438a24d9675f79c6db"
NETCONF_COMMIT = "602979a6a8be1d351bf4a2c9d709525087ab3b06"


def ocudu_sources(split: str = "monolithic") -> dict[str, dict[str, str]]:
    """The per-component source refs for one OCUDU gNB."""
    functions = ("gnb",) if split == "monolithic" else ("cu_cp", "cu_up", "du")
    sources = {role: {"tag": OCUDU_TAG} for role in functions}
    sources["o1_adapter"] = {"commit": O1_ADAPTER_COMMIT}
    sources["netconf"] = {"commit": NETCONF_COMMIT}
    return sources


def ocudu_config(
    *, split: str = "monolithic", **overrides: Any
) -> dict[str, Any]:
    """A complete ``gnbs[].ocudu`` block."""
    config: dict[str, Any] = {
        "build": "auto",
        "march": "auto",
        "sources": ocudu_sources(split),
    }
    config.update(overrides)
    return config


def radio_hw(
    pf: str = RADIO_PF, vf_pci: str = "0000:01:00.1", **extra: Any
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
            "registry": "192.0.2.10:32000",
            "access_ip": "192.0.2.10",
            "argo_node": "worker-2",
        },
        "nodes": {
            "worker-1": {"cni_iface": "ens18"},
            "worker-6": {
                "cni_iface": "eno1",
            },
        },
        "transport": {
            "enabled": True,
            "namespace": "tp-net",
            "node": "worker-1",
            # Mandatory: the runner does not generate a fabric of its own.  This
            # is the reference deployment's seven switches.
            "topology": "ka6g-reference.json",
        },
        "cores": [
            {
                "id": "core1",
                "namespace": "core",
                "node": "worker-1",
                "attach": {"amf": "s5", "upf": "s6"},
            }
        ],
        "gnbs": [
            {
                "id": "gnb1",
                "namespace": "ran",
                "node": "worker-6",
                "core": "core1",
                "attach": {"n2": "s1", "n3": "s2"},
                "ocudu": ocudu_config(),
                "radio": {
                    "plmn": "00101",
                    "tac": 1,
                    "gnb_id": 411,
                    "pci": 1,
                    "slices": [1, 2, 3],
                    **radio_hw(ru_mac="02:00:00:00:00:01"),
                },
            }
        ],
        "xapps": ["kpm", "ccc"],
        "argo": {"enabled": True, "cron": False},
    }


def two_radio_config() -> dict[str, Any]:
    cfg = reference_config()
    cfg["nodes"]["worker-7"] = {"cni_iface": "eno1"}
    cfg["cores"].append(
        {
            "id": "core2",
            "namespace": "core-2",
            "node": "worker-1",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    )
    cfg["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "worker-7",
            "core": "core2",
            "attach": {"n2": "s1", "n3": "s2"},
            "ocudu": ocudu_config(),
            "radio": {
                "plmn": "00102",
                "tac": 2,
                "gnb_id": 412,
                "pci": 2,
                "slices": [1],
                **radio_hw(vf_pci="0000:01:00.2"),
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
    cfg["nodes"]["worker-7"] = {"cni_iface": "eno1"}
    cfg["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "worker-7",
            "core": "core1",  # same core as gnb1
            "attach": {"n2": "s1", "n3": "s2"},
            "ocudu": ocudu_config(),
            "radio": {
                "plmn": "00101",
                "tac": 1,
                "gnb_id": 412,
                "pci": 2,
                "slices": [3, 4],
                **radio_hw(vf_pci="0000:01:00.2"),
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
    cfg["cores"].append(
        {
            "id": "core2",
            "namespace": "core-2",
            "node": "worker-1",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    )
    for node in ("worker-7", "worker-8"):
        cfg["nodes"][node] = {"cni_iface": "eno1"}
    cfg["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "worker-7",
            "core": "core1",  # shares core1 with gnb1
            "attach": {"n2": "s1", "n3": "s2"},
            "ocudu": ocudu_config(),
            "radio": {
                "plmn": "00101",
                "tac": 1,
                "gnb_id": 412,
                "pci": 2,
                **radio_hw(vf_pci="0000:01:00.2"),
            },
        }
    )
    cfg["gnbs"].append(
        {
            "id": "gnb3",
            "namespace": "ran-3",
            "node": "worker-8",
            "core": "core2",  # its own core
            "attach": {"n2": "s1", "n3": "s2"},
            "ocudu": ocudu_config(),
            "radio": {
                "plmn": "00102",
                "tac": 2,
                "gnb_id": 413,
                "pci": 3,
                **radio_hw(vf_pci="0000:01:00.3"),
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


def exposed_interfaces(plan: addressing.AddressPlan) -> list[tuple[str, str, str]]:
    """The ``(host, interface, ip)`` triples the Mininet chart will attach.

    That is the contract between the two rendered artifacts: the topology names
    the interfaces and their addresses, ``exposedNodes`` names the hosts that
    must hand them to the pod.  Reconstructing the annotation here (instead of
    reading it from the values) is what keeps a renderer from listing an
    interface the topology does not define.
    """
    from runner.render import mininet, topology

    values = mininet.render(plan)
    document = topology.render_topology(plan)
    out: list[tuple[str, str, str]] = []
    for host in values["exposedNodes"]:
        assert host in document["nodes"], f"{host} is not a topology node"
        assert document["nodes"][host]["type"] == "host", f"{host} is a switch"
        for name, cfg in document["nodes"][host]["interfaces"].items():
            if cfg.get("origin") == "multus":
                out.append((host, name, cfg["ip"]))
    return out
