"""Two radios sharing one core.

A core is one NF set, so a second gNB may point at the same ``cores[].id``.  In
that case the radios must **share** the AMF/UPF addresses, the UE pools, the
webui port and the core release — and each radio keeps its own emulated-access
subnets, VLAN and link block so its path stays independent.

These tests pin that down, because the natural mistake is to allocate a second
set of core blocks per radio (which is what the per-pair plan used to do).
"""

from __future__ import annotations

import json

from runner import addressing, config
from runner.render import core as core_render
from runner.render import mininet as mininet_render
from runner.render import topology as topology_render
from runner.render import xapps as xapps_render
from tests.conftest import exposed_interfaces, ocudu_config, radio_hw
from runner.steps import build_deploy


def test_one_core_n_radios(shared_core_plan) -> None:
    assert len(shared_core_plan.cores) == 1
    assert len(shared_core_plan.pairs) == 2
    assert shared_core_plan.cores[0].gnb_count == 2


def test_radios_share_the_core_addresses(shared_core_plan) -> None:
    first, second = shared_core_plan.pairs

    # Same AMF/UPF: they belong to the core, not to the radio.
    assert first.amf_n2_ip == second.amf_n2_ip == "172.21.6.94/22"
    assert first.upf_n3_ip == second.upf_n3_ip == "172.21.8.95/22"
    assert first.n2_block == second.n2_block == "172.21.4.0/22"
    assert first.ue_pool_data == second.ue_pool_data == "10.45.0.0/16"
    assert first.webui_nodeport == second.webui_nodeport == 30002


def test_radios_keep_distinct_access_addressing(shared_core_plan) -> None:
    first, second = shared_core_plan.pairs

    assert first.n2_access_net != second.n2_access_net
    assert first.gnb_access_n2_ip != second.gnb_access_n2_ip
    assert first.vlan_n3 != second.vlan_n3
    assert first.link_net != second.link_net

    # Direct mode: both live inside the shared core block, at different hosts.
    assert first.gnb_direct_n2_ip == "172.21.6.96/22"
    assert second.gnb_direct_n2_ip == "172.21.6.97/22"
    assert first.gnb_direct_n3_ip == "172.21.8.96/22"
    assert second.gnb_direct_n3_ip == "172.21.8.97/22"


def test_second_gnb_does_not_consume_more_core_blocks(shared_core_plan) -> None:
    """A second radio must not push the next core's blocks forward."""
    cfg = json.loads(json.dumps(__import__("tests.conftest", fromlist=["x"]).shared_core_config()))
    cfg["cores"].append(
        {
            "id": "core2",
            "namespace": "core-2",
            "node": "worker-1",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    )
    cfg["nodes"]["worker-8"] = {"cni_iface": "eno1"}
    cfg["gnbs"].append(
        {
            "id": "gnb3",
            "namespace": "ran-3",
            "node": "worker-8",
            "core": "core2",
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
    plan = addressing.build(config.parse(cfg))
    assert plan.core("core2").n2_block == "172.21.12.0/22"
    assert plan.core("core2").n3_block == "172.21.16.0/22"


def test_core_values_route_to_every_radio(shared_core_plan) -> None:
    values = core_render.render(shared_core_plan, shared_core_plan.cores[0])
    multus = values["multus"]

    # One NAD address for the core ...
    assert multus["amf"]["ipAdd"] == "172.21.6.94"
    # ... and one route per radio.
    assert [r["dst"] for r in multus["mininetRoutes"]["amf"]] == [
        "10.0.2.0/24",
        "10.0.4.0/24",
    ]
    assert [r["dst"] for r in multus["mininetRoutes"]["upf"]] == [
        "10.0.3.0/24",
        "10.0.5.0/24",
    ]
    assert {r["gw"] for r in multus["mininetRoutes"]["amf"]} == {"172.21.6.200"}


def test_core_serves_the_union_of_radio_slices(shared_core_plan) -> None:
    values = core_render.render(shared_core_plan, shared_core_plan.cores[0])

    # gnb1 announces 1/2/3, gnb2 announces 3/4 -> the core serves 1/2/3/4.
    asserted = [s["sst"] for s in values["open5gs"]["amf"]["config"]["plmnList"][0]["s_nssai"]]
    assert asserted == [1, 2, 3, 4]
    assert [n["sst"] for n in values["open5gs"]["nssf"]["config"]["nsiList"]] == [1, 2, 3, 4]
    subscriber = values["subscriberJob"]["slices"]
    assert [s["sst"] for s in subscriber] == [1, 2, 3, 4]
    assert sum(1 for s in subscriber if s["default_indicator"]) == 1


def test_topology_has_one_core_host_pair_and_one_host_per_radio(shared_core_plan) -> None:
    document = topology_render.render_topology(shared_core_plan)
    hosts = {k: v for k, v in document["nodes"].items() if v["type"] == "host"}

    # 2 gNB hosts + 1 AMF + 1 UPF (not 2 triads).
    assert len(hosts) == 4
    assert sum(1 for h in hosts.values() if h["labels"]["nf_type"] == "gnb") == 2
    assert sum(1 for h in hosts.values() if h["labels"]["nf_type"] == "amf") == 1
    assert sum(1 for h in hosts.values() if h["labels"]["nf_type"] == "upf") == 1

    amf = next(h for h in hosts.values() if h["labels"]["nf_type"] == "amf")
    # One fabric port per radio, each with its own /30.
    assert len(amf["ip"]) == 2
    assert len(amf["routes"]) == 2

    upf = next(h for h in hosts.values() if h["labels"]["nf_type"] == "upf")
    # One trunk port carrying both radios' VLANs ...
    assert len(upf["vlan_subinterfaces"]) == 2
    assert len(upf["routes"]) == 2
    trunk = next(
        link for link in document["links"] if link["src"] == "h4" and link["dst"] == "s6"
    )
    assert sorted(trunk["vlan_trunks"]) == [10, 30]


def test_mininet_pod_gets_core_side_once_and_radio_side_per_radio(shared_core_plan) -> None:
    values = mininet_render.render(shared_core_plan)
    interfaces = {name for _, name, _ in exposed_interfaces(shared_core_plan)}

    # 2 core-side interfaces + 2 radio-side interfaces per radio.
    assert len(interfaces) == 6
    for interface in ("n2-amf", "n3-upf"):
        assert interface in interfaces
        assert f"{interface}-2" not in interfaces
    for interface in ("n2-gnb", "n3-gnb"):
        assert interface in interfaces
        assert f"{interface}-2" in interfaces
    # One host per attachment point, and no host that would carry nothing.
    assert len(values["exposedNodes"]) == 4


def test_core_is_deployed_once(shared_core_plan, tmp_path) -> None:
    descriptors = xapps_render.render(shared_core_plan)
    deploy = build_deploy(shared_core_plan, tmp_path, descriptors=descriptors)
    names = deploy.step_names()

    assert names.count("core-core1") == 1
    assert "gnb-gnb1" in names and "gnb-gnb2" in names
    # The core step must run before any gNB step.
    assert names.index("core-core1") < names.index("gnb-gnb1")


def test_gateway_and_shared_addresses_are_not_duplicated(shared_core_plan) -> None:
    """The collision check must not flag the addresses two radios share."""
    labels = [label for label, _ in addressing._static_addresses(shared_core_plan)]
    assert sum(1 for label in labels if "AMF N2" in label) == 1
    assert sum(1 for label in labels if "mininet n2 gateway" in label) == 1
