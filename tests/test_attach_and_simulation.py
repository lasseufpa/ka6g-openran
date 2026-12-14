"""Attachment points and the simulated fleet.

Two things are under test here:

* **Where traffic enters the emulated network.**  Every gNB plane (N2/N3) and
  every core half (AMF/UPF) either names a fabric switch or says ``direct``.
  The topology must place a gateway host on exactly that switch, and a direct
  plane must produce no host, no link and no route at all.
* **The simulated gNBs.**  ``kind: ueransim`` + ``count`` expands into individual
  gNBs with derived addresses and derived IMSIs, packaged into one release per
  (namespace, core), and the core's subscriber range must cover exactly those
  IMSIs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from runner import addressing, config, fabric
from runner.render import render_all
from runner.render import core as core_render
from runner.render import mininet as mininet_render
from runner.render import topology as topology_render
from runner.render import ueransim as ueransim_render
from runner.steps import build_deploy
from tests.conftest import radio_hw, reference_config

# --------------------------------------------------------------------------- #
# attach: where each plane enters the fabric
# --------------------------------------------------------------------------- #


def _link_to(document: dict, node: str, switch: str) -> list[dict]:
    return [
        link
        for link in document["links"]
        if link["src"] == node and link["dst"] == switch
    ]


def _switch_of(document: dict, node: str) -> dict[str, str]:
    """``{plane: switch}`` for one gateway host, from its links."""
    out: dict[str, str] = {}
    for link in document["links"]:
        if link["src"] != node:
            continue
        # The first link is N2, the second N3 (the order they are created in).
        out["n2" if not out else "n3"] = link["dst"]
    return out


def test_reference_attach_points_reproduce_the_reference_switches(
    reference_plan,
) -> None:
    """The shipped example points at the switches the live testbed uses."""
    pair = reference_plan.pairs[0]

    assert (pair.n2_switch, pair.n3_switch) == ("s1", "s2")
    assert pair.n2_switch == "s1" and pair.uses_transport_n2
    core_plan = reference_plan.cores[0]
    assert (core_plan.amf_switch, core_plan.upf_switch) == ("s5", "s6")

    document = topology_render.render_topology(reference_plan)
    assert _switch_of(document, pair.node_gnb) == {"n2": "s1", "n3": "s2"}
    assert _switch_of(document, core_plan.node_amf) == {"n2": "s5"}
    assert _switch_of(document, core_plan.node_upf) == {"n2": "s6"}


def test_attach_moves_the_gateway_to_the_named_switch() -> None:
    cfg = reference_config()
    cfg["gnbs"][0]["attach"] = {"n2": "s3", "n3": "s7"}
    cfg["cores"][0]["attach"] = {"amf": "s4", "upf": "s7"}
    plan = addressing.build(config.parse(cfg))

    document = topology_render.render_topology(plan)
    pair = plan.pairs[0]
    assert _switch_of(document, pair.node_gnb) == {"n2": "s3", "n3": "s7"}
    assert _switch_of(document, plan.cores[0].node_amf) == {"n2": "s4"}
    assert _switch_of(document, plan.cores[0].node_upf) == {"n2": "s7"}

    # Both gNB planes on one switch get their own port and their own link id,
    # or Mininet builds a document with two links on one port.
    assert len(_link_to(document, pair.node_gnb, "s7")) == 1
    switches = [
        name for name, node in document["nodes"].items() if node["type"] == "switch"
    ]
    for switch in switches:
        used = [
            link["dst_port"]
            for link in document["links"]
            if link["dst"] == switch
        ]
        assert len(used) == len(set(used)), f"duplicate port on {switch}"


def test_one_switch_for_both_planes_keeps_the_links_apart() -> None:
    cfg = reference_config()
    cfg["gnbs"][0]["attach"] = "s3"
    plan = addressing.build(config.parse(cfg))
    document = topology_render.render_topology(plan)

    links = _link_to(document, plan.pairs[0].node_gnb, "s3")
    assert len(links) == 2
    assert len({link["link_id"] for link in links}) == 2
    assert len({link["dst_port"] for link in links}) == 2
    assert len({link["src_port"] for link in links}) == 2


def test_direct_plane_has_no_host_no_link_and_no_gateway() -> None:
    cfg = reference_config()
    cfg["gnbs"][0]["attach"] = {"n2": "direct", "n3": "direct"}
    cfg["cores"][0]["attach"] = {"amf": "direct", "upf": "direct"}
    plan = addressing.build(config.parse(cfg))
    pair = plan.pairs[0]

    # The whole transport is still deployed, but nothing uses it.
    document = topology_render.render_topology(plan)
    assert pair.node_gnb not in document["nodes"]
    assert plan.cores[0].node_amf not in document["nodes"]
    assert plan.cores[0].node_upf not in document["nodes"]
    assert not [link for link in document["links"] if link["src"].startswith("h")]
    assert mininet_render.render(plan)["exposedNodes"] == []

    # The gNB sits on the core's own subnets, and the core has no routes.
    nads = render_all(plan)[f"gnb/{pair.pair.gnb.id}/nads.yaml"]
    n2 = json.loads(nads[0]["spec"]["config"])
    assert n2["ipam"]["addresses"] == [{"address": pair.gnb_direct_n2_ip}]
    assert "routes" not in n2["ipam"]
    values = core_render.render(plan, plan.cores[0])
    assert values["multus"]["mode"] == "direct"
    assert "mininetRoutes" not in values["multus"]


def test_mixed_planes_are_independent() -> None:
    """N2 through the fabric and N3 direct, on both ends."""
    cfg = reference_config()
    cfg["gnbs"][0]["attach"] = {"n2": "s1", "n3": "direct"}
    cfg["cores"][0]["attach"] = {"amf": "s5", "upf": "direct"}
    plan = addressing.build(config.parse(cfg))
    pair = plan.pairs[0]

    document = topology_render.render_topology(plan)
    gnb_host = document["nodes"][pair.node_gnb]
    assert list(gnb_host["interfaces"]) == [pair.mn_if_n2_gnb]
    assert "vlan_subinterfaces" not in gnb_host
    assert "gnb-amf" in gnb_host["routes"]
    assert "gnb-upf1" not in gnb_host["routes"]
    # The UPF has no fabric host at all; the AMF does.
    assert plan.cores[0].node_upf not in document["nodes"]
    assert plan.cores[0].node_amf in document["nodes"]

    values = core_render.render(plan, plan.cores[0])
    assert values["multus"]["mode"] == "mininet"
    # The AMF keeps a route back to the access subnet, through its own gateway.
    assert values["multus"]["mininetRoutes"]["amf"] == [
        {"dst": pair.n2_access_net, "gw": plan.cores[0].mininet_n2_gw_ip.split("/")[0]}
    ]
    assert values["multus"]["mininetRoutes"]["upf"] == []

    nads = render_all(plan)[f"gnb/{pair.pair.gnb.id}/nads.yaml"]
    n3 = json.loads(nads[1]["spec"]["config"])
    assert n3["ipam"]["addresses"] == [{"address": pair.gnb_direct_n3_ip}]


def test_gnb_may_not_use_fabric_the_core_does_not_have() -> None:
    cfg = reference_config()
    cfg["cores"][0]["attach"] = {"amf": "direct", "upf": "s6"}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "gnbs[gnb1].attach.n2" in str(excinfo.value)
    assert "AMF" in str(excinfo.value)


def test_unknown_switch_is_refused_at_load() -> None:
    cfg = reference_config()
    cfg["gnbs"][0]["attach"] = {"n2": "s42", "n3": "s2"}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "is not a switch of the emulated fabric" in str(excinfo.value)
    assert "s1, s2" in str(excinfo.value)


def test_direct_gNB_on_a_fabric_core_is_allowed() -> None:
    """A fabric core serves direct radios too; only the reverse is impossible."""
    cfg = reference_config()
    cfg["gnbs"][0]["attach"] = "direct"
    plan = addressing.build(config.parse(cfg))
    assert plan.uses_transport is False
    # The core keeps its N2/N3 hosts only if some radio still uses them; none
    # does here, so the fabric is deployed but carries nothing.
    document = topology_render.render_topology(plan)
    assert not [name for name in document["nodes"] if name.startswith("h")]
    assert any("unused" in w for w in plan.testbed.warnings)


# --------------------------------------------------------------------------- #
# transport.topology: extending a packaged fabric
# --------------------------------------------------------------------------- #


def test_packaged_topology_supplies_the_switch_names() -> None:
    cfg = reference_config()
    cfg["transport"]["topology"] = "germany.json"
    cfg["gnbs"][0]["attach"] = {"n2": "s27", "n3": "s29"}
    cfg["cores"][0]["attach"] = {"amf": "s38", "upf": "s38"}
    plan = addressing.build(config.parse(cfg))

    document = topology_render.render_topology(plan)
    # The packaged fabric is kept, and the gateways are added to it.
    assert "s27" in document["nodes"] and "gnb0" in document["nodes"]
    assert _switch_of(document, plan.pairs[0].node_gnb) == {"n2": "s27", "n3": "s29"}
    assert document["spec"]["vlan"] is True
    # The base document keeps its own QoS profiles; ours are added next to them.
    assert "germany-000" in document["qos_profiles"]
    assert "fast_access" in document["qos_profiles"]


def test_access_subnets_avoid_the_packaged_topology_addresses() -> None:
    cfg = reference_config()
    cfg["transport"]["topology"] = "germany.json"
    plan = addressing.build(config.parse(cfg))
    pair = plan.pairs[0]

    forbidden = fabric.networks(fabric.load("germany.json"))
    import ipaddress

    for net in (pair.n2_access_net, pair.n3_access_net):
        allocated = ipaddress.ip_network(net)
        assert not any(allocated.overlaps(item) for item in forbidden)
    # germany.json already uses 10.0.2.128/28 and 10.0.3.128/28, so the first
    # two blocks the default allocation would have used are skipped.
    assert (pair.n2_access_net, pair.n3_access_net) == ("10.0.4.0/24", "10.0.5.0/24")


def test_missing_topology_file_is_refused() -> None:
    cfg = reference_config()
    cfg["transport"]["topology"] = "nope.json"
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "not found" in str(excinfo.value)
    assert "germany.json" in str(excinfo.value)


def test_topology_is_required_when_the_transport_is_enabled() -> None:
    """There is no built-in fabric: the file decides the switches."""
    cfg = reference_config()
    cfg["transport"].pop("topology")
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "transport.topology: required" in str(excinfo.value)
    assert "topologies/" in str(excinfo.value)


def test_topology_may_be_a_repository_relative_path() -> None:
    cfg = reference_config()
    cfg["transport"]["topology"] = "topologies/ka6g-reference.json"
    assert config.parse(cfg).transport.topology == "topologies/ka6g-reference.json"


def test_topology_without_switches_is_refused(tmp_path) -> None:
    path = tmp_path / "no-switches.json"
    path.write_text(
        json.dumps(
            {
                "metadata": {"name": "x", "version": "1"},
                "nodes": {"h9": {"type": "host"}},
                "links": [],
            }
        ),
        encoding="utf-8",
    )
    cfg = reference_config()
    cfg["transport"]["topology"] = str(path)
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "declares no node of type 'switch'" in str(excinfo.value)


def test_a_topology_file_of_any_shape_can_be_attached_to(tmp_path) -> None:
    """A three-switch fabric is enough; nothing about it is hardcoded."""
    path = tmp_path / "mine.json"
    path.write_text(
        json.dumps(
            {
                "metadata": {"name": "mine", "version": "1"},
                "spec": {"vlan": False},
                "qos_profiles": {},
                "nodes": {
                    "a": {
                        "type": "switch",
                        "dpid": "0000000000000001",
                        "protocol": "OpenFlow13",
                    },
                    "b": {
                        "type": "switch",
                        "dpid": "0000000000000002",
                        "protocol": "OpenFlow13",
                    },
                },
                "links": [
                    {
                        "link_id": "link-a-b",
                        "src": "a",
                        "src_port": 1,
                        "dst": "b",
                        "dst_port": 1,
                        "profile": "high_speed",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    cfg = reference_config()
    cfg["transport"]["topology"] = str(path)
    cfg["gnbs"][0]["attach"] = {"n2": "a", "n3": "b"}
    cfg["cores"][0]["attach"] = {"amf": "a", "upf": "b"}
    plan = addressing.build(config.parse(cfg))

    document = topology_render.render_topology(plan)
    assert set(document["nodes"]) == {"a", "b", "h1", "h2", "h3"}
    # `spec.vlan` is forced on: the generated N3 trunks need it.
    assert document["spec"]["vlan"] is True
    # The only link the file defines is kept, and the attachment links avoid
    # the ports it already uses.
    assert "link-a-b" in [link["link_id"] for link in document["links"]]
    for switch in ("a", "b"):
        used = [
            link["dst_port"] for link in document["links"] if link["dst"] == switch
        ]
        assert len(used) == len(set(used))


def test_attach_is_required_for_every_entry() -> None:
    cfg = reference_config()
    cfg["gnbs"][0].pop("attach")
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "gnbs[0].attach: required" in str(excinfo.value)

    cfg = reference_config()
    cfg["cores"][0].pop("attach")
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "cores[0].attach: required" in str(excinfo.value)


def test_half_an_attach_block_is_refused() -> None:
    cfg = reference_config()
    cfg["gnbs"][0]["attach"] = {"n2": "s1"}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "attach.n3: required" in str(excinfo.value)

    cfg = reference_config()
    cfg["cores"][0]["attach"] = {"amf": "s5"}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "attach.upf: required" in str(excinfo.value)


def test_disabled_transport_makes_every_plane_direct() -> None:
    """One flag turns the emulated network off; the attach plan stays in place."""
    cfg = reference_config()
    cfg["transport"]["enabled"] = False
    parsed = config.parse(cfg)  # `topology` and `attach` are still there

    assert parsed.transport.enabled is False
    assert any(
        "every `attach` point is ignored" in warning for warning in parsed.warnings
    )
    plan = addressing.build(parsed)
    assert plan.uses_transport is False
    assert all(not pair.uses_transport for pair in plan.pairs)
    assert plan.pairs[0].gnb_n2_ip == plan.pairs[0].gnb_direct_n2_ip


def test_direct_attach_is_available_while_the_transport_is_enabled() -> None:
    """A core and a gNB may bypass the emulated network with it deployed."""
    cfg = reference_config()
    cfg["cores"][0]["attach"] = "direct"
    cfg["gnbs"][0]["attach"] = "direct"
    parsed = config.parse(cfg)
    plan = addressing.build(parsed)

    assert parsed.transport.enabled is True
    assert plan.uses_transport is False
    # Nothing asks for the fabric, so it is not deployed -- and the runner says
    # so instead of leaving an idle privileged pod behind.
    assert any("is NOT deployed" in w for w in parsed.warnings)
    # The fabric is still describable (a file is configured), with no attachment
    # host in it.
    document = topology_render.render_topology(plan)
    assert not [name for name in document["nodes"] if name.startswith("h")]


def test_one_attached_plane_is_enough_to_deploy_the_fabric() -> None:
    cfg = reference_config()
    cfg["cores"][0]["attach"] = {"amf": "s5", "upf": "direct"}
    cfg["gnbs"][0]["attach"] = {"n2": "s1", "n3": "direct"}
    parsed = config.parse(cfg)
    plan = addressing.build(parsed)

    assert plan.uses_transport is True
    assert not any("is NOT deployed" in w for w in parsed.warnings)
    document = topology_render.render_topology(plan)
    # Only the N2 side of the fabric exists: no UPF host, no N3 VLAN.
    assert plan.cores[0].node_upf not in document["nodes"]
    assert _switch_of(document, plan.pairs[0].node_gnb) == {"n2": "s1"}


# --------------------------------------------------------------------------- #
# the simulated fleet
# --------------------------------------------------------------------------- #


def _sim_config(**entry) -> dict:
    cfg = reference_config()
    gnb = {
        "id": "sim",
        "namespace": "sim",
        "node": "worker-1",
        "core": "core1",
        "kind": "ueransim",
        "count": 3,
        "attach": {"n2": "s3", "n3": "s7"},
        "radio": {"plmn": "00101", "tac": 1, "slices": [1]},
        "ues": {"count": 20, "podSize": 10},
    }
    gnb.update(entry)
    cfg["gnbs"].append(gnb)
    return cfg


def test_count_expands_into_individual_gNBs() -> None:
    plan = addressing.build(config.parse(_sim_config()))
    ids = [pair.pair.gnb.id for pair in plan.pairs]

    # A fleet always numbers its members, even when the count is one, so growing
    # the fleet never renames a gNB that already exists.
    assert ids == ["gnb1", "sim-1", "sim-2", "sim-3"]
    assert all(pair.pair.gnb.simulated for pair in plan.pairs[1:])
    assert not plan.pairs[0].pair.gnb.simulated


def test_simulated_ues_get_one_contiguous_imsi_block_per_core() -> None:
    plan = addressing.build(config.parse(_sim_config()))
    sims = plan.pairs[1:]

    assert [pair.ue_count for pair in sims] == [20, 20, 20]
    assert [pair.ue_start_imsi for pair in sims] == [
        "001010000100000",
        "001010000100020",
        "001010000100040",
    ]
    core_plan = plan.cores[0]
    assert core_plan.sim_ue_count == 60
    assert core_plan.sim_ue_start_imsi == "001010000100000"
    # A real gNB keeps the fields empty, and its NETCONF port is still allocated.
    assert plan.pairs[0].ue_count == 0
    assert plan.pairs[0].netconf_nodeport == 30831
    # A simulator has no NETCONF server, so it must not consume the band.
    assert all(pair.netconf_nodeport is None for pair in sims)


def test_a_second_core_starts_a_new_imsi_block() -> None:
    cfg = _sim_config()
    cfg["cores"].append(
        {
            "id": "core2",
            "namespace": "core-2",
            "node": "worker-1",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    )
    cfg["nodes"]["worker-7"] = {"cni_iface": "eno1"}
    cfg["gnbs"].append(
        {
            "id": "sim2",
            "namespace": "sim-2",
            "node": "worker-7",
            "core": "core2",
            "kind": "ueransim",
            "attach": {"n2": "s3", "n3": "s7"},
            "radio": {"plmn": "00102", "tac": 2, "slices": [1]},
            "ues": {"count": 5},
        }
    )
    plan = addressing.build(config.parse(cfg))

    assert plan.cores[0].sim_ue_start_imsi == "001010000100000"
    assert plan.cores[1].sim_ue_start_imsi == "001020000200000"
    assert plan.cores[1].sim_ue_count == 5


def test_core_provisions_exactly_the_simulated_range() -> None:
    plan = addressing.build(config.parse(_sim_config()))
    values = core_render.render(plan, plan.cores[0])
    rng = values["subscriberJob"]["range"]

    assert rng["startImsi"] == "001010000100000"
    assert rng["count"] == 60
    assert rng["dnn"] == "oai-1"
    assert len(rng["key"]) == 32 and len(rng["opc"]) == 32

    # Without a fleet the chart keeps its own range, so nothing changes for the
    # reference deployment.
    plain = addressing.build(config.parse(reference_config()))
    assert "range" not in core_render.render(plain, plain.cores[0])["subscriberJob"]


def test_ueransim_values_describe_the_whole_fleet() -> None:
    plan = addressing.build(config.parse(_sim_config()))
    releases = ueransim_render.releases(plan)

    assert [release.name for release in releases] == ["ueransim-core1"]
    release = releases[0]
    assert release.namespace == "sim"
    values = ueransim_render.render(plan, release)

    # Objects are `<release>-gnb-<id>`; two releases in one namespace must not
    # write the same names.
    assert values["nameOverride"] == "ueransim-core1"
    assert values["network"]["amfIp"] == "172.21.6.94"
    assert values["network"]["master"] == "ens18"
    assert [gnb["name"] for gnb in values["gnbs"]] == ["sim-1", "sim-2", "sim-3"]
    # Traffic is off unless the entry asks for it: the chart default points at
    # an iperf server this scenario does not deploy.
    assert values["traffic"] == {"enabled": False}
    for gnb, pair in zip(values["gnbs"], plan.pairs[1:]):
        assert gnb["n2"] == {
            "ip": pair.gnb_access_n2_ip,
            "gateway": pair.gnb_access_n2_gw,
            "destination": pair.n2_block,
        }
        assert gnb["n3"]["destination"] == pair.n3_block
        assert gnb["ues"]["startImsi"] == pair.ue_start_imsi


def test_a_direct_simulated_gNB_gets_no_gateway() -> None:
    cfg = _sim_config(attach="direct")
    # The real gNB has to bypass the fabric as well, or it would need an AMF
    # that this core no longer offers.
    cfg["gnbs"][0]["attach"] = "direct"
    cfg["cores"][0]["attach"] = "direct"
    plan = addressing.build(config.parse(cfg))
    values = ueransim_render.render(plan, ueransim_render.releases(plan)[0])

    for gnb, pair in zip(values["gnbs"], plan.pairs[1:]):
        assert gnb["n2"] == {"ip": pair.gnb_direct_n2_ip}
        assert gnb["n3"] == {"ip": pair.gnb_direct_n3_ip}
        assert gnb["switch"] == "direct"


def test_one_release_per_namespace_and_core() -> None:
    cfg = _sim_config()
    # A second fleet on the same core, in its own namespace, is its own release.
    cfg["gnbs"].append(
        {
            "id": "lab",
            "namespace": "sim-b",
            "node": "worker-1",
            "core": "core1",
            "kind": "ueransim",
            "attach": {"n2": "s3", "n3": "s7"},
            "radio": {"plmn": "00101", "tac": 1},
            "ues": {"count": 4},
        }
    )
    plan = addressing.build(config.parse(cfg))
    releases = ueransim_render.releases(plan)

    assert [(r.namespace, r.name) for r in releases] == [
        ("sim", "ueransim-core1"),
        ("sim-b", "ueransim-core1"),
    ]
    # Same release name, different namespaces: allowed, and each carries only
    # its own gNBs.
    assert [len(r.pairs) for r in releases] == [3, 1]


def test_deploy_plan_deploys_the_fleet_after_the_core(tmp_path) -> None:
    plan = addressing.build(config.parse(_sim_config()))
    rendered = render_all(plan)
    from runner.render import write

    write(rendered, tmp_path)
    deploy = build_deploy(plan, tmp_path, descriptors=rendered["xapps/descriptors.json"])
    names = deploy.step_names()

    assert "ueransim-core1" in names
    assert names.index("core-core1") < names.index("ueransim-core1")
    # A simulated gNB is not an OCUDU release and must not get a gNB step.
    assert "gnb-sim-1" not in names
    assert "gnb-gnb1" in names
    # ... and it has no OCUDU artifacts.
    assert not (tmp_path / "gnb" / "sim-1").exists()
    # Values are keyed by namespace AND release: a release name alone is only
    # unique within a namespace (see the two-fleets test below).
    assert (tmp_path / "ueransim" / "sim" / "ueransim-core1" / "values.yaml").exists()


def test_derived_ids_and_release_names_are_unique() -> None:
    cfg = _sim_config()
    cfg["gnbs"].append(dict(cfg["gnbs"][-1]))  # same id again
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "duplicate value 'sim-1'" in str(excinfo.value)


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (
            lambda g: g["radio"].update(gnb_id=5),
            "a simulated gNB has no identity of its own",
        ),
        (
            lambda g: g["radio"].update(vf_pci="0000:01:00.1"),
            "a simulated gNB has no SR-IOV VF",
        ),
        (
            lambda g: g["radio"].update(dl_arfcn=632192),
            "a simulated gNB has no cell centre of its own",
        ),
        (lambda g: g.update(count=0), "needs at least one gNB"),
        (lambda g: g["ues"].update(podSize=0), "podSize: must be >= 1"),
        (lambda g: g["ues"].update(count=-1), "count: must be >= 0"),
        (
            lambda g: g.update(traffic={"enabled": True}),
            "serverAddress: required when traffic is enabled",
        ),
        (lambda g: g.update(traffic={"enable": True}), "unknown key(s) 'enable'"),
        (
            # The chart's gNB/UE configs hardcode SST 1: anything else would be
            # served by the core and never used by the simulator.
            lambda g: g["radio"].update(slices=[1, 2]),
            "announces SST 1 only",
        ),
    ],
)
def test_simulated_entry_is_validated(mutate, expected) -> None:
    cfg = _sim_config()
    mutate(cfg["gnbs"][-1])
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert expected in str(excinfo.value)


def test_a_real_gNB_cannot_declare_a_fleet() -> None:
    cfg = reference_config()
    cfg["gnbs"][0]["count"] = 2
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "only a simulated gNB" in str(excinfo.value)


def test_one_release_cannot_span_two_nodes() -> None:
    cfg = _sim_config()
    cfg["nodes"]["worker-7"] = {"cni_iface": "eno1"}
    cfg["gnbs"].append(
        {
            "id": "sim2",
            "namespace": "sim",
            "node": "worker-7",
            "core": "core1",
            "kind": "ueransim",
            "attach": {"n2": "s3", "n3": "s7"},
            "radio": {"plmn": "00101", "tac": 1},
            "ues": {"count": 1},
        }
    )
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "one Helm release" in str(excinfo.value)


def test_the_ops_loop_does_not_gate_the_simulator() -> None:
    from runner.render import argo

    plan = addressing.build(config.parse(_sim_config()))
    catalog = argo.render_instances(plan)

    assert [stack["id"] for stack in catalog["stacks"]] == ["gnb1"]
    by_id = {entry["id"]: entry for entry in catalog["gnbs"]}
    assert by_id["sim-1"]["kind"] == "ueransim"
    assert by_id["sim-1"]["gnbDeploy"] is None
    assert by_id["gnb1"]["gnbDeploy"] == "ocudu-gnb"


# --------------------------------------------------------------------------- #
# the ops loop: what it checks, and in what order
# --------------------------------------------------------------------------- #


def _rendered(plan) -> dict:
    import yaml

    from runner.render import argo

    rendered = argo.render_workflow_template(plan)
    document = yaml.safe_load(rendered)
    document["_text"] = rendered
    return document


def _parameters(document: dict) -> dict[str, str]:
    return {
        entry["name"]: entry.get("value")
        for entry in document["spec"]["arguments"]["parameters"]
    }


def _template(document: dict, name: str) -> dict:
    return next(t for t in document["spec"]["templates"] if t["name"] == name)


def test_the_fleet_reaches_the_gate_one_entry_per_release() -> None:
    """`sims` is the fleet, in the shape `verify-ueransim.sh` reads.

    The unit is the RELEASE, not the gNB, because that is how the chart deploys
    them: every member of a release shares the AMF address, the node and the
    macvlan parent, so a per-gNB list would let the gate look for a StatefulSet
    that cannot exist on its own.
    """
    from runner.render import argo

    plan = addressing.build(config.parse(_sim_config()))
    catalog = argo.render_instances(plan)

    assert catalog["sims"] == [
        {
            "ns": "sim",
            "release": "ueransim-core1",
            "gnbs": [
                {"id": "sim-1", "ues": 20},
                {"id": "sim-2", "ues": 20},
                {"id": "sim-3", "ues": 20},
            ],
        }
    ]


def test_a_scenario_without_a_fleet_does_not_gate_it(reference_plan) -> None:
    """No simulator, no red row: `simGate` is rendered from the config."""
    document = _rendered(reference_plan)
    parameters = _parameters(document)

    assert parameters["simGate"] == "false"
    assert json.loads(parameters["sims"]) == []
    # The chain still exists (a hand-written manifest must stay deployable) but
    # its only entry point is a `when` that is false.
    reconcile = _template(document, "reconcile-all")
    sim = [step for group in reconcile["steps"] for step in group if step["name"] == "sim"]
    assert sim and "simGate" in sim[0]["when"]


def test_a_scenario_with_a_fleet_gates_it() -> None:
    plan = addressing.build(config.parse(_sim_config()))
    document = _rendered(plan)
    parameters = _parameters(document)

    assert parameters["simGate"] == "true"
    assert json.loads(parameters["sims"]) == [
        {
            "ns": "sim",
            "release": "ueransim-core1",
            "gnbs": [
                {"id": "sim-1", "ues": 20},
                {"id": "sim-2", "ues": 20},
                {"id": "sim-3", "ues": 20},
            ],
        }
    ]


def test_the_simulated_chain_cannot_blame_what_it_cannot_fix() -> None:
    """An absent fleet is a fact about the scenario, not a fault to restart.

    `gate:ueransim-missing` means the release is not there and `gate:ueransim-
    deps` means the namespace is unreadable; restarting a StatefulSet that does
    not exist cannot change either, and a `wait` that retries for minutes on a
    fleet the config never asked for is how a monitor turns into noise.
    """
    plan = addressing.build(config.parse(_sim_config()))
    document = _rendered(plan)

    chain = _template(document, "chain-sim")
    steps = {step["name"]: step for group in chain["steps"] for step in group}
    assert list(steps) == ["check-sim", "fix-sim", "settle-sim"]
    for name in ("fix-sim", "settle-sim"):
        when = steps[name]["when"]
        assert "'gate:ueransim-missing'" in when
        assert "'gate:ueransim-deps'" in when
    # The check itself runs the gate script with the rendered fleet.
    check = steps["check-sim"]["arguments"]["parameters"]
    assert {p["name"]: p["value"] for p in check}["script"] == "verify-ueransim.sh"
    assert "workflow.parameters.sims" in {p["name"]: p["value"] for p in check}["sims"]
    # And so does the retry, or it would wait against an empty fleet.
    settle = steps["settle-sim"]["arguments"]["parameters"]
    assert "workflow.parameters.sims" in {p["name"]: p["value"] for p in settle}["sims"]


def test_independent_layers_run_in_parallel(reference_plan) -> None:
    """The loop's wall-clock time is the SLOWEST branch, not the sum.

    Every step pod pays 40-90 s of scheduling and start-up before its script
    runs, so a linear chain of eight pods is a 4-7 minute pass whatever the
    checks do. Adding the simulated RAN to that chain would have cost another
    three pods of latency; putting it in the same parallel group costs nothing.
    The per-stack chain stays sequential on purpose: the core must be checked
    before the gNB that attaches to it.
    """
    document = _rendered(reference_plan)
    reconcile = _template(document, "reconcile-all")

    groups = reconcile["steps"]
    assert len(groups) == 2, "expected one parallel group plus the assert group"
    layers = [step["name"] for step in groups[0]]
    assert layers == [
        "ric",
        "stack",
        "nori",
        "sim",
        "ptp",
        "influx",
        "xapp",
        "ccc",
        "rapp",
    ]
    # Nothing in the parallel group orders itself against a sibling: `depends`
    # inside a step group silently serialises it again.
    assert not any("depends" in step for step in groups[0])
    # The decider runs AFTER all of them, once per stack.
    assert [step["name"] for step in groups[1]] == ["assert"]


def test_the_ccc_gate_follows_the_configured_xapps(reference_plan) -> None:
    """A scenario that does not deploy CCC must not be gated on it.

    `chain-ccc` guards every step on `cccGate`, but the parameter has to be
    rendered from `xapps` for that to mean anything: left at the template's
    hand-written `true`, a KPM-only scenario reported a dead xApp every pass —
    and an acting loop tried to restart one that was never deployed.
    """
    assert _parameters(_rendered(reference_plan))["cccGate"] == "true"

    cfg = reference_config()
    cfg["xapps"] = ["kpm"]
    plan = addressing.build(config.parse(cfg))
    assert _parameters(_rendered(plan))["cccGate"] == "false"


def test_every_gated_chain_is_guarded_at_its_entry_point(reference_plan) -> None:
    """A chain skipped mid-way breaks on outputs it never produced.

    Argo resolves `{{steps.X.outputs.parameters.verdict}}` BEFORE it evaluates
    the `when` expression, so if the first step of a chain is skipped its
    successors fail with "unable to substitute" and the whole pass goes red.  A
    chain therefore has to be gated at its ENTRY point in `reconcile-all`, not
    only inside — which is what `nori`, `sim` and `ccc` all do (ccc was missing
    it, and a KPM-only scenario went red with `check-ccc: Skipped`).
    """
    group = _template(_rendered(reference_plan), "reconcile-all")["steps"][0]
    guards = {step["name"]: step.get("when", "") for step in group}
    for chain, gate in (
        ("nori", "noriGate"),
        ("sim", "simGate"),
        ("ptp", "ptpGate"),
        ("ccc", "cccGate"),
        ("rapp", "rappGate"),
    ):
        assert gate in guards[chain], f"the {chain} chain is not guarded on {gate}"


def test_two_fleets_on_one_core_get_their_own_values_file(tmp_path) -> None:
    """Two releases may share a NAME; they must not share a values file.

    A Helm release name is only namespace-scoped, so a fleet on the emulated
    transport (`sim`) and one attached directly (`sim-direct`) are both called
    `ueransim-core1`.  Keyed by release name alone they rendered to ONE path, the
    second overwrote the first, and `apply` handed the same file to both — one
    fleet silently taking the other's switch, addresses and IMSI block, which
    then fails to attach for reasons nothing in the loop can attribute.
    """
    import copy

    import yaml

    from runner.render import write
    from runner.render import ueransim as ueransim_render
    from runner.steps import build_deploy

    cfg = _sim_config()
    direct = copy.deepcopy(cfg["gnbs"][-1])
    direct.update(id="sim-direct", namespace="sim-direct", attach="direct")
    direct["ues"] = {"count": 5, "podSize": 5}
    cfg["gnbs"].append(direct)
    plan = addressing.build(config.parse(cfg))

    releases = ueransim_render.releases(plan)
    # Same release name (Helm scopes it by namespace), different values file.
    assert [r.name for r in releases] == ["ueransim-core1", "ueransim-core1"]
    assert [r.namespace for r in releases] == ["sim", "sim-direct"]
    assert len({r.values_path for r in releases}) == 2

    rendered = render_all(plan)
    write(rendered, tmp_path)
    helm_steps = [
        step.commands[0]
        for step in build_deploy(
            plan,
            tmp_path,
            e2term_addr="1.2.3.4",
            e2term_port=36421,
            descriptors=rendered["xapps/descriptors.json"],
        ).steps
        if step.commands and "ka6g-ueransim" in " ".join(step.commands[0].argv)
    ]
    by_ns = {c.argv[c.argv.index("-n") + 1]: c.argv[c.argv.index("-f") + 1] for c in helm_steps}
    assert set(by_ns) == {"sim", "sim-direct"}
    assert len(set(by_ns.values())) == 2, "both releases were handed one file"
    for ns, path in by_ns.items():
        assert f"/{ns}/" in path
        # The file each step reads describes THAT release's attachment.
        values = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        assert (values["gnbs"][0]["switch"] == "direct") == (ns == "sim-direct")
