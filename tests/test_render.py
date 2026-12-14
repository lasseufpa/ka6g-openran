"""Rendered artifacts must be right *and* must match the reference deployment.

``test_topology_matches_reference`` is the load-bearing one: the committed
``tn-mininet-charts/mininet/files/topology.json`` is what the live testbed runs
today, so generating an equivalent document from the config proves the whole
indirection before any multi-radio work depends on it.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from runner import addressing
from runner.observability import InfluxEndpoint
from runner.render import argo as argo_render
from runner.render import render_all
from runner.render import core as core_render
from runner.render import gnb as gnb_render
from runner.render import mininet as mininet_render
from runner.render import topology as topology_render
from runner.render import xapps as xapps_render
from tests.conftest import exposed_interfaces

REPO = Path(__file__).resolve().parents[1]
#: The topology the runner generated for the reference deployment before the
#: attach points and the simulated fleet existed.  It lives with the tests (the
#: chart ships examples, not this document) and is the guard against a refactor
#: silently moving a host, a port or a route on the live testbed.
REFERENCE_TOPOLOGY = REPO / "tests" / "data" / "reference-topology.json"

INFLUX = InfluxEndpoint(
    url="http://influxdb2.database.svc.cluster.local:8086",
    org="example-org",
    bucket="ran_metrics",
    token="test-token",
    source="test",
)


def _norm(value):
    """`ip`/`mac` may be a string or a list in the schema; compare as lists."""
    if isinstance(value, str):
        return [value]
    return value


def _normalise(doc: dict) -> dict:
    """Normalise the string-or-list fields of every host node."""
    import copy

    doc = copy.deepcopy(doc)
    for node in doc["nodes"].values():
        if node.get("type") == "host":
            node["ip"] = _norm(node.get("ip"))
            node["mac"] = _norm(node.get("mac"))
    return doc


def test_topology_matches_reference(reference_plan) -> None:
    generated = _normalise(topology_render.render_topology(reference_plan))
    reference = _normalise(json.loads(REFERENCE_TOPOLOGY.read_text(encoding="utf-8")))

    assert generated["controllers"] == reference["controllers"]
    assert generated["nodes"] == reference["nodes"]
    assert generated["slices"] == reference["slices"]
    assert generated["qos_profiles"] == reference["qos_profiles"]
    # The topology file may carry documentation in `spec.extensions`; only the
    # VLAN switch changes what Mininet does.
    assert generated["spec"]["vlan"] is True
    assert reference["spec"]["vlan"] is True
    # Links are compared as a set keyed by id: the fabric links come from the
    # topology file and the gateway links are appended, so the order differs
    # from the old generated document while the network is the same.
    assert {link["link_id"]: link for link in generated["links"]} == {
        link["link_id"]: link for link in reference["links"]
    }
    # The single-UPF plan must not resurrect the second N3 path.
    assert "h4" not in generated["nodes"]
    assert not any("upf2" in link["link_id"] for link in generated["links"])


def test_two_radios_get_disjoint_paths(two_radio_plan) -> None:
    document = topology_render.render_topology(two_radio_plan)
    first, second = two_radio_plan.pairs

    # Different host triads ...
    assert {first.node_gnb, first.node_amf, first.node_upf}.isdisjoint(
        {second.node_gnb, second.node_amf, second.node_upf}
    )
    # ... attached to different ports on the shared switches ...
    access = [
        link
        for link in document["links"]
        if link["src"].startswith("h") and link["dst"] in {"s1", "s2", "s5", "s6", "s7"}
    ]
    ports_by_pair = {}
    for link in access:
        ports_by_pair.setdefault(link["src"], []).append((link["dst"], link["dst_port"]))
    assert ports_by_pair[first.node_gnb] != ports_by_pair[second.node_gnb]

    # ... with VLAN ids that do not overlap.  A VLAN id is scoped to one access
    # link (each host owns its own veth to a switch port), so the invariant is
    # "no pair reuses another pair's VLANs", not "every VLAN is globally unique".
    pair_vlans = {
        first.ordinal: {first.vlan_n3},
        second.ordinal: {second.vlan_n3},
    }
    assert pair_vlans[first.ordinal].isdisjoint(pair_vlans[second.ordinal])

    trunks = {link["src"]: set(link.get("vlan_trunks") or ()) for link in access}
    assert set(trunks[first.node_gnb]) == pair_vlans[first.ordinal]
    assert set(trunks[second.node_gnb]) == pair_vlans[second.ordinal]

def test_core_values_match_reference(reference_plan) -> None:
    values = core_render.render(reference_plan, reference_plan.cores[0])
    multus = values["multus"]

    assert multus["mode"] == "mininet"
    assert multus["amf"]["ipAdd"] == "172.21.6.94"
    assert multus["amf"]["netmask"] == 22
    assert multus["amf"]["master"] == "ens18"
    assert multus["amf"]["namespace"] == "core"
    assert multus["upf"]["ipAdd"] == "172.21.8.95"
    assert multus["upf"]["master"] == "ens18"
    # Pinned MACs: the radio caches this IP -> MAC pair, so a random one per
    # core pod recreation blackholes NGAP/GTP-U towards the previous pod.
    from runner.render.gnb import mac_for

    assert multus["amf"]["mac"] == mac_for("172.21.6.94")
    assert multus["upf"]["mac"] == mac_for("172.21.8.95")
    assert multus["amf"]["mac"] != multus["upf"]["mac"]
    assert multus["mininetRoutes"]["amf"] == [
        {"dst": "10.0.2.0/24", "gw": "172.21.6.200"}
    ]
    assert multus["mininetRoutes"]["upf"] == [
        {"dst": "10.0.3.0/24", "gw": "172.21.8.200"}
    ]

    amf = values["open5gs"]["amf"]["config"]
    assert amf["taiList"] == [{"plmn_id": {"mcc": "001", "mnc": "01"}, "tac": [1]}]
    assert [s["sst"] for s in amf["plmnList"][0]["s_nssai"]] == [1, 2, 3]
    assert values["open5gs"]["nssf"]["config"]["nsiList"][0]["sst"] == 1
    assert values["subscriberJob"]["slices"][0] == {"sst": 1, "default_indicator": True}

    # Placement is data: the core runs wherever `cores[].control_node` says, and
    # the UPF wherever `cores[].upf_node` says (defaulting to the same node).
    # Nothing here may be inferred from the radio's node.
    assert values["open5gs"]["upf"]["nodeSelector"] == {
        "kubernetes.io/hostname": "worker-1"
    }
    assert values["open5gs"]["amf"]["nodeSelector"] == {
        "kubernetes.io/hostname": "worker-1"
    }

    # The provisioner Job is a pod like any other, and the chart's own default
    # pins it to `worker-1`.  The core step waits for it (`--wait-for-jobs`),
    # so on any other site an un-pinned Job is unschedulable and the deploy hangs
    # on a pod that can never start -- measured on a 3-node lab, where the Job sat
    # Pending for 5 minutes on `0/3 nodes ... didn't match Pod's node affinity`.
    assert values["subscriberJob"]["nodeSelector"] == {
        "kubernetes.io/hostname": "worker-1"
    }

    subnets = [s["addr"] for s in values["open5gs"]["smf"]["config"]["subnetList"]]
    assert subnets == ["10.45.0.1/16", "10.46.0.1/16"]
    assert [s["dev"] for s in values["open5gs"]["upf"]["config"]["subnetList"]] == [
        "ogstun",
        "ogstun2",
    ]
    assert values["open5gs"]["webui"]["service"]["nodePort"] == 30002


def test_core_direct_mode_drops_mininet_routes() -> None:
    from tests.conftest import reference_config
    from runner import config as config_mod

    raw = reference_config()
    raw["transport"] = {"enabled": False}
    plan = addressing.build(config_mod.parse(raw))
    values = core_render.render(plan, plan.cores[0])
    assert values["multus"]["mode"] == "direct"
    assert "mininetRoutes" not in values["multus"]


def test_core_values_match_the_hand_maintained_file(reference_plan) -> None:
    """The rendered core must carry the same *shapes* as the reference values.

    The key names matter as much as the values: the charts render `subnetList`
    entries verbatim, so `subnet:` instead of `addr:` silently produces a session
    pool with no address and the SMF aborts in `ogs_pfcp_ue_ip_free` the first
    time a UE releases a session.  Comparing against the hand-maintained file is
    what catches a typo of that kind.
    """
    import yaml

    reference = yaml.safe_load(
        (REPO / "core-helm-charts" / "open5gs" / "open5gs" / "values.yaml").read_text(
            encoding="utf-8"
        )
    )
    values = core_render.render(reference_plan, reference_plan.cores[0])
    ref_open5gs = reference["open5gs"]

    # Keys whose value is site data (which node runs what), not chart shape.
    # They must exist; their value is asserted against the config in
    # `test_core_placement_comes_from_the_config`.
    site_data = {("multus", "amf", "master"), ("multus", "upf", "master")}

    # The override is sparse: every key it emits must agree with the reference,
    # and anything it omits is inherited from the chart's own values.
    def assert_subset(got, want, where, path=()):
        for key, value in got.items():
            assert key in want, f"{where}.{key}: emitted but absent from the reference"
            here = (*path, key)
            if isinstance(value, dict):
                assert_subset(value, want[key], f"{where}.{key}", here)
            elif here in site_data:
                continue
            else:
                assert value == want[key], f"{where}.{key}: {value!r} != {want[key]!r}"

    assert_subset(values["open5gs"]["smf"]["config"], ref_open5gs["smf"]["config"], "smf")
    assert_subset(values["open5gs"]["upf"]["config"], ref_open5gs["upf"]["config"], "upf")
    assert_subset(values["open5gs"]["amf"]["config"], ref_open5gs["amf"]["config"], "amf")
    assert_subset(values["open5gs"]["nssf"]["config"], ref_open5gs["nssf"]["config"], "nssf")
    assert_subset(values["open5gs"]["nrf"]["config"], ref_open5gs["nrf"]["config"], "nrf")

    # The `multus` block is scenario data from top to bottom: NIC names,
    # N2/N3 addresses, MACs, routes.  The chart deliberately ships none of it
    # (one address per core), so only the KEY NAMES are compared -- a renamed
    # key would silently stop being honoured by the NAD template.
    assert set(values["multus"]) == set(reference["multus"])
    for half in ("amf", "upf"):
        assert set(values["multus"][half]) == set(reference["multus"][half])


def test_core_placement_comes_from_the_config() -> None:
    """The UPF goes where `upf_node` says, and nowhere else.

    The runner used to pin the UPF to the primary radio's node and leave the
    control plane on `cores[].node`.  Two placements derived from two different
    inputs made the file unable to express "everything on the core node", and
    left a single `cni_iface` per node doing double duty for the AMF and the
    UPF.
    """
    from runner import config as config_mod
    from tests.conftest import reference_config

    raw = reference_config()
    raw["nodes"]["worker-8"] = {"cni_iface": "eno9"}
    raw["cores"][0] = {
        "id": "core1",
        "namespace": "core",
        "control_node": "worker-1",
        "upf_node": "worker-8",
        "attach": {"amf": "s5", "upf": "s6"},
    }
    plan = addressing.build(config_mod.parse(raw))
    values = core_render.render(plan, plan.cores[0])

    assert values["open5gs"]["upf"]["nodeSelector"] == {
        "kubernetes.io/hostname": "worker-8"
    }
    assert values["open5gs"]["amf"]["nodeSelector"] == {
        "kubernetes.io/hostname": "worker-1"
    }
    # Each macvlan names a NIC of the node its pod runs on -- never the other's.
    assert values["multus"]["upf"]["master"] == "eno9"
    assert values["multus"]["amf"]["master"] == "ens18"
    # Every other control-plane NF stays with the control node.
    for nf in ("smf", "nrf", "nssf", "ausf", "udm", "udr", "pcf", "webui"):
        assert values["open5gs"][nf]["nodeSelector"] == {
            "kubernetes.io/hostname": "worker-1"
        }, nf


def test_gnb_values_carry_node_hardware_and_e2(reference_plan) -> None:
    values = gnb_render.render(
        reference_plan, reference_plan.pairs[0], e2term_addr="10.233.21.173"
    )
    assert values["nodeSelector"] == {"kubernetes.io/hostname": "worker-6"}
    assert values["sriovConfig"]["extendedResourceName"] == "openshift.io/ocududpdkresource"

    config = yaml.safe_load(values["config"]["gnb-config.yml"])
    assert config["hal"]["eal_args"] == (
        "--lcores (0-15)@(6-21) --socket-mem=2048 -a 0000:01:00.1"
    )
    # The EAL mask is a physical-CPU mask: every CPU the app pins threads to must
    # lie inside it, else sched_setaffinity fails and the DU aborts at boot. The
    # mask was 4-19 while the affinities named 19-21, i.e. a latent boot failure.
    def _cpus(spec: object) -> set[int]:
        out: set[int] = set()
        for part in str(spec).split(","):
            lo, _, hi = part.partition("-")
            out.update(range(int(lo), int(hi or lo) + 1))
        return out

    eal = config["hal"]["eal_args"]
    lcore_cpus = _cpus(eal.split("@", 1)[1].split(" ", 1)[0].strip("()"))
    affinities = config["expert_execution"]["affinities"]
    assert _cpus(affinities["main_pool_cpus"]) <= lcore_cpus
    assert _cpus(affinities["ofh"]["timing_cpu"]) <= lcore_cpus
    for txrx_cpu in affinities["ofh"]["txrx_cpus"]:
        assert _cpus(txrx_cpu) <= lcore_cpus
    assert config["e2"]["addrs"] == ["10.233.21.173"]
    assert values["o1"]["netconfServer"]["service"]["nodePort"] == 30831
    assert values["persistence"]["hostPath"]["path"] == "/mnt/debugging-logs"


def test_gnb_o1_datastore_identity_is_patched(two_radio_plan) -> None:
    second = two_radio_plan.pairs[1]
    values = gnb_render.render(two_radio_plan, second)
    xml = values["o1Config"]["o1-config.xml"]

    assert "<gNBId>412</gNBId>" in xml
    assert "<gNBId>411</gNBId>" not in xml
    assert "<nRPCI>2</nRPCI>" in xml
    assert "<nRTAC>2</nRTAC>" in xml
    assert "<mcc>001</mcc>" in xml and "<mnc>02</mnc>" in xml
    # Pair 2's N2 block is 172.21.12.0/22, so its AMF sits at 172.21.14.94.
    assert "<remoteAddress>172.21.14.94</remoteAddress>" in xml

    # The reference gNB keeps its own identity.
    first_xml = gnb_render.render(two_radio_plan, two_radio_plan.pairs[0])["o1Config"][
        "o1-config.xml"
    ]
    assert "<gNBId>411</gNBId>" in first_xml
    assert "<remoteAddress>172.21.6.94</remoteAddress>" in first_xml


def test_gnb_nads_mininet_vs_direct(two_radio_plan) -> None:
    from runner import config as config_mod
    from tests.conftest import two_radio_config

    pair = two_radio_plan.pairs[0]
    mininet_nads = gnb_render.render_nads(two_radio_plan, pair)
    assert [n["metadata"]["name"] for n in mininet_nads] == ["ocudu-gnb-n2", "ocudu-gnb-n3"]
    assert all(n["metadata"]["namespace"] == "ran" for n in mininet_nads)

    n2 = json.loads(mininet_nads[0]["spec"]["config"])
    assert n2["master"] == "eno1"
    assert n2["ipam"]["addresses"] == [{"address": "10.0.2.92/24"}]
    assert {"dst": "172.21.4.0/22", "gw": "10.0.2.254"} in n2["ipam"]["routes"]

    n3 = json.loads(mininet_nads[1]["spec"]["config"])
    assert n3["ipam"]["routes"] == [{"dst": "172.21.8.0/22", "gw": "10.0.3.254"}]

    # Direct mode: core subnets, no gateways.
    raw = two_radio_config()
    raw["transport"] = {"enabled": False}
    direct_plan = addressing.build(config_mod.parse(raw))
    direct_nads = gnb_render.render_nads(direct_plan, direct_plan.pairs[0])
    dn2 = json.loads(direct_nads[0]["spec"]["config"])
    assert dn2["ipam"]["addresses"] == [{"address": "172.21.6.96/22"}]
    assert "routes" not in dn2["ipam"]


def test_nads_pin_a_deterministic_mac(two_radio_plan) -> None:
    """The IP<->MAC pair must survive pod recreations (2026-12-07).

    macvlan invents a random MAC per pod SANDBOX while the address is static, so
    a peer's cached ARP entry is invalidated by every restart of the other side.
    On the live testbed that turned a gNB restart into an N2 outage: the AMF kept
    sending NGAP to the previous pod's MAC.
    """
    from runner.render.gnb import mac_for

    pair = two_radio_plan.pairs[0]
    nads = gnb_render.render_nads(two_radio_plan, pair)
    configs = [json.loads(n["spec"]["config"]) for n in nads]
    for config in configs:
        address = config["ipam"]["addresses"][0]["address"]
        assert config["mac"] == mac_for(address)
        # locally administered + unicast, and stable for the same address
        assert config["mac"].startswith("02:aa:")
        assert config["mac"] == mac_for(address)
    assert configs[0]["mac"] != configs[1]["mac"]


def test_mininet_values_expose_every_attachment_host(two_radio_plan) -> None:
    values = mininet_render.render(two_radio_plan)

    # One gateway host per gNB and per core half; all of them are attachment
    # points, so all of them must be handed to the Mininet pod.
    assert values["exposedNodes"] == ["h1", "h2", "h3", "h4", "h5", "h6"]
    interfaces = {name for _, name, _ in exposed_interfaces(two_radio_plan)}
    for interface in ("n2-amf", "n3-upf", "n2-gnb", "n3-gnb"):
        assert interface in interfaces
    # Pair 2 keeps the same names with a "-2" suffix.
    for interface in ("n2-amf-2", "n3-upf-2", "n2-gnb-2", "n3-gnb-2"):
        assert interface in interfaces
    assert "n3-upf2" not in interfaces
    assert values["image"]["repository"] == "192.0.2.10:32000/twinlink-mininet"


def test_xapps_descriptor_is_patched(two_radio_plan) -> None:
    rendered = xapps_render.render(two_radio_plan, influx=INFLUX)
    kpm = rendered["kpm"]["document"]

    assert kpm["containers"][0]["image"]["registry"] == "192.0.2.10:32000"
    assert kpm["appenv"]["INFLUX_URL"] == INFLUX.url
    assert kpm["appenv"]["INFLUX_BUCKET"] == "ran_metrics"
    # Two radios: the per-node list must not exclude the second one.
    assert kpm["controls"]["subscription"]["e2NodeList"] == []

    ccc = rendered["ccc"]["document"]
    assert ccc["controls"]["ccc_slicing"]["targets"] == []


def test_xapps_keep_the_node_list_for_a_single_radio(reference_plan) -> None:
    rendered = xapps_render.render(reference_plan, influx=INFLUX)
    kpm = rendered["kpm"]["document"]
    assert kpm["controls"]["subscription"]["e2NodeList"], "single radio keeps its targets"


def test_render_all_produces_one_artifact_per_instance(two_radio_plan) -> None:
    rendered = render_all(two_radio_plan, e2term_addr="10.233.21.173", influx=INFLUX)
    assert "mininet/topology.json" in rendered
    for core_id in ("core1", "core2"):
        assert f"core/{core_id}/values.yaml" in rendered
    for gnb_id in ("gnb1", "gnb2"):
        assert f"gnb/{gnb_id}/values.yaml" in rendered
        assert f"gnb/{gnb_id}/nads.yaml" in rendered


def _datastore_identity(xml: str) -> str:
    """The datastore with the radio's own hardware blanked out.

    The hand-maintained file describes the LIVE radio (its VF BDF and RU MAC);
    the fixture's radio is a different VF. Those leaves are expected to differ --
    every other leaf must not, or O1 mode would deploy a different identity than
    the file says.
    """
    import re

    xml = re.sub(
        r"<network_interface>[^<]*</network_interface>",
        "<network_interface/>",
        xml,
    )
    xml = re.sub(r"<ru_mac_addr>[^<]*</ru_mac_addr>", "<ru_mac_addr/>", xml)
    return re.sub(r"(<eal_args>[^<]*?-a )[^ <]+", r"\1VF", xml)


def test_reference_gnb_values_match_the_hand_maintained_file(reference_plan) -> None:
    """Rendering the reference config must not change what the chart receives.

    The generated file is layered *on top of* the hand-maintained values, so any
    key it repeats has to hold the same value -- otherwise the runner would
    silently re-configure the live gNB.  ``o1Config`` in particular must stay
    byte-identical for the reference instance: same gNB id, PLMN, TAC, PCI and
    AMF address.
    """
    import yaml

    reference = yaml.safe_load(
        (REPO / "ran-helm-charts" / "ocudu-gnb" / "values.yaml").read_text(encoding="utf-8")
    )
    values = gnb_render.render(reference_plan, reference_plan.pairs[0])

    # The repository comes from the scenario's registry and the tag is the
    # OCUDU build it selects (built from vendor/ by runner/images.py).
    assert values["image"]["repository"] == (
        f"{reference_plan.testbed.cluster.registry}/ocudu/ocudu/gnb"
    )
    assert values["image"]["tag"] == reference_plan.testbed.gnbs[0].ocudu.sources["gnb"].ref
    assert values["nodeSelector"] == reference["nodeSelector"]
    # Sparse override: only the path is emitted, the rest of the block is
    # inherited from the reference file by Helm's deep merge.
    assert (
        values["persistence"]["hostPath"]["path"]
        == reference["persistence"]["hostPath"]["path"]
    )
    assert values["sriovConfig"] == reference["sriovConfig"]
    assert values["podAnnotations"] == reference["podAnnotations"]
    assert (
        values["o1"]["netconfServer"]["service"]["nodePort"]
        == reference["o1"]["netconfServer"]["service"]["nodePort"]
    )
    assert values["o1Config"] == reference["o1Config"] or _datastore_identity(
        values["o1Config"]["o1-config.xml"]
    ) == _datastore_identity(reference["o1Config"]["o1-config.xml"]), (
        "the O1 datastore changed for the reference instance beyond the radio's "
        "own hardware: check the leaf substitutions in runner/render/gnb.py"
    )
    # The non-O1 config block is patched in place: for the reference instance the
    # result must be byte-identical to what the hand-maintained file ships, so
    # enabling/disabling O1 never changes the gNB's identity.
    assert values["config"] == reference["config"]


def test_gnb_e2_block_follows_the_resolved_address(reference_plan) -> None:
    """E2 is native now: its RIC address is a list leaf (`addrs`), and the
    runner substitutes the derived ClusterIP into both the datastore and the
    non-O1 config."""
    import yaml

    pair = reference_plan.pairs[0]
    with_addr = gnb_render.render(reference_plan, pair, e2term_addr="10.233.99.99")
    config = yaml.safe_load(with_addr["config"]["gnb-config.yml"])
    assert config["e2"]["addrs"] == ["10.233.99.99"]
    assert "<addrs>10.233.99.99</addrs>" in with_addr["o1Config"]["o1-config.xml"]

    without_addr = gnb_render.render(reference_plan, pair)
    chart = yaml.safe_load(
        (REPO / "ran-helm-charts" / "ocudu-gnb" / "values.yaml").read_text(encoding="utf-8")
    )
    assert without_addr["config"] == chart["config"], (
        "without a derived address the chart's own E2 target must be left alone; "
        "the runner must not invent one"
    )


def test_radio_hardware_is_patched_into_the_chart_config(two_radio_plan) -> None:
    """The chart carries placeholders; the radio's own VF must reach every leaf.

    `hal.eal_args` was patched but the OFH leaves were not, so a chart that
    shipped site values made this work by accident and a generic chart would
    deploy a gNB bound to a VF that does not exist on the host.
    """
    values = gnb_render.render(two_radio_plan, two_radio_plan.pairs[1])
    config = values["config"]["gnb-config.yml"]

    assert "network_interface: 0000:01:00.2" in config
    assert "network_interface: 0000:01:00.1" not in config

    o1 = values["o1Config"]["o1-config.xml"]
    assert "<network_interface>0000:01:00.2</network_interface>" in o1
    assert "<network_interface>0000:01:00.1</network_interface>" not in o1


def test_the_configured_cell_centre_reaches_both_datastores() -> None:
    """A site that tunes elsewhere must not deploy the reference frequency."""
    from runner import config as config_mod
    from tests.conftest import reference_config

    raw = reference_config()
    raw["gnbs"][0]["radio"].update(dl_arfcn=632192, band=77)
    plan = addressing.build(config_mod.parse(raw))
    values = gnb_render.render(plan, plan.pairs[0])

    o1 = values["o1Config"]["o1-config.xml"]
    assert "<arfcnDL>632192</arfcnDL>" in o1
    assert "<arfcnUL>632192</arfcnUL>" in o1
    assert "<band>77</band>" in o1
    assert "<arfcnDL>623334</arfcnDL>" not in o1

    config = yaml.safe_load(values["config"]["gnb-config.yml"])
    assert config["cell_cfg"]["dl_arfcn"] == 632192
    assert config["cell_cfg"]["band"] == 77


# --------------------------------------------------------------------------- #
# Argo: the ops loop must iterate data, not hardcoded namespaces
# --------------------------------------------------------------------------- #


def test_gnb_naming_comes_from_the_kind_profile(reference_plan) -> None:
    """Chart, release, Deployment and NAD names are one profile, not literals.

    `kind` selects the implementation; the steps and the Argo catalog must ask
    for its names, otherwise adding OpenAirInterface would deploy the right
    values under the wrong release -- or point the gates at `ocudu-gnb` while a
    different Deployment runs.
    """
    from runner.config import GnbKind
    from runner.render.gnb import PROFILES, profile
    from runner.steps import build_destroy

    ocudu = profile(GnbKind.OCUDU)
    assert (ocudu.chart, ocudu.release, ocudu.deploy) == (
        "ocudu-gnb",
        "ocudu-gnb",
        "ocudu-gnb",
    )
    assert PROFILES[GnbKind.OCUDU] is ocudu

    catalog = argo_render.render_instances(reference_plan)
    assert [g["gnbDeploy"] for g in catalog["gnbs"]] == [ocudu.deploy]
    assert [s["gnbDeploy"] for s in catalog["stacks"]] == [ocudu.deploy]

    # Teardown is likewise profile-driven: release name and NAD names.
    step = next(s for s in build_destroy(reference_plan).steps if s.name == "gnb-gnb1")
    argvs = [" ".join(command.argv) for command in step.commands]
    assert any(f"helm uninstall {ocudu.release}" in a for a in argvs), argvs
    assert any(
        f"{ocudu.nad_n2} {ocudu.nad_n3}" in a for a in argvs
    ), argvs


def test_argo_catalog_matches_the_reference_deployment(reference_plan) -> None:
    catalog = argo_render.render_instances(reference_plan)

    assert catalog["transport"] == {"namespace": "tp-net"}
    assert [c["namespace"] for c in catalog["cores"]] == ["core"]
    assert [g["namespace"] for g in catalog["gnbs"]] == ["ran"]
    assert catalog["stacks"] == [
        {
            "id": "gnb1",
            "nsCore": "core",
            "nsRan": "ran",
            "gnbDeploy": "ocudu-gnb",
            "amfDeploy": "open5gs-amf",
            # A monolithic gNB is ONE function, so the loop runs one gNB gate.
            "gnbFunctions": ["ocudu-gnb:monolithic"],
        }
    ]
    # ... and the final assertion re-checks that same list.
    assert catalog["gnbGate"] is True
    assert catalog["gnbAssertions"] == ["ocudu-gnb:monolithic"]


def test_argo_catalog_covers_several_cores_and_a_shared_core(two_radio_plan) -> None:
    """gnb2 is moved onto core1: two stacks, one core, two ran namespaces."""
    from tests.conftest import radio_hw, reference_config
    from runner import config as config_mod

    raw = reference_config()
    from tests.conftest import ocudu_config

    raw["nodes"]["worker-7"] = {"cni_iface": "eno1"}
    raw["gnbs"].append(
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
                **radio_hw(vf_pci="0000:01:00.2"),
            },
        }
    )
    plan = addressing.build(config_mod.parse(raw))
    catalog = argo_render.render_instances(plan)

    assert [s["nsCore"] for s in catalog["stacks"]] == ["core", "core"]
    assert [s["nsRan"] for s in catalog["stacks"]] == ["ran", "ran-2"]
    # The core knows both radios are attached to it.
    assert catalog["cores"][0]["gnbs"] == ["gnb1", "gnb2"]


def test_argo_rbac_is_empty_for_the_reference_namespaces(reference_plan) -> None:
    """ran/core/tp-net are already in ops/argo/rbac.yaml: no drift to add."""
    assert argo_render.render_rbac(reference_plan) == []


def test_argo_rbac_clones_roles_for_extra_namespaces() -> None:
    from tests.conftest import reference_config, two_radio_config
    from runner import config as config_mod

    # two_radio_config has core-2/ran-2 in addition to core/ran.
    plan = addressing.build(config_mod.parse(two_radio_config()))
    objects = argo_render.render_rbac(plan)
    by_key = {(o["kind"], o["metadata"]["namespace"]) for o in objects}

    assert by_key == {
        ("Role", "core-2"),
        ("RoleBinding", "core-2"),
        ("Role", "ran-2"),
        ("RoleBinding", "ran-2"),
    }

    # A cloned Role must carry the reference rules verbatim, only re-homed.
    base = {
        (d["kind"], d["metadata"]["namespace"]): d
        for d in yaml.safe_load_all(argo_render.rbac_path().read_text(encoding="utf-8"))
        if d
    }
    clone = next(
        o for o in objects if o["kind"] == "Role" and o["metadata"]["namespace"] == "core-2"
    )
    assert clone["rules"] == base[("Role", "core")]["rules"]
    assert clone["metadata"]["name"] == base[("Role", "core")]["metadata"]["name"]


def test_argo_template_is_rendered_with_the_stacks(reference_plan, mixed_core_plan) -> None:
    single = yaml.safe_load(argo_render.render_workflow_template(reference_plan))
    stacks = {p["name"]: p["value"] for p in single["spec"]["arguments"]["parameters"]}["stacks"]
    assert json.loads(stacks) == argo_render.render_instances(reference_plan)["stacks"]
    assert len(json.loads(stacks)) == 1

    many = yaml.safe_load(argo_render.render_workflow_template(mixed_core_plan))
    stacks = {p["name"]: p["value"] for p in many["spec"]["arguments"]["parameters"]}["stacks"]
    assert [(s["nsCore"], s["nsRan"]) for s in json.loads(stacks)] == [
        ("core", "ran"),
        ("core", "ran-2"),
        ("core-2", "ran-3"),
    ]


def test_argo_template_fans_out_only_the_per_stack_layers(reference_plan) -> None:
    document = yaml.safe_load(argo_render.render_workflow_template(reference_plan))
    templates = {t["name"]: t for t in document["spec"]["templates"]}

    assert document["spec"]["entrypoint"] == "reconcile-all"

    # The singleton chains exist and carry no fan-out.
    for name in ("chain-ric", "chain-influx", "chain-xapp", "chain-ccc"):
        assert name in templates
        assert all("withParam" not in s for step in templates[name]["steps"] for s in step)

    # The per-stack template is the one that receives the stack namespace, plus
    # the list of gNB functions it must gate.
    stack_template = templates["reconcile-stack"]
    inputs = [p["name"] for p in stack_template["inputs"]["parameters"]]
    assert inputs == ["nsCore", "nsRan", "gnbFunctions"]

    # The two fan-out steps are the stack work and the per-stack decider.
    fanouts = [
        step
        for step in templates["reconcile-all"]["steps"]
        for step in step
        if "withParam" in step
    ]
    assert [f["name"] for f in fanouts] == ["stack", "assert"]
    assert all(f["withParam"] == "{{workflow.parameters.stacks}}" for f in fanouts)

    # `chain-gnb` fans out INSIDE a stack, one gate per gNB function: one for a
    # monolithic gNB, three for a CU/DU split. It is the only nested fan-out, and
    # it is fed by the stack item rather than by a workflow parameter.
    gnb_fanout = templates["chain-gnb"]["steps"][0][0]
    assert gnb_fanout["withParam"] == "{{inputs.parameters.gnbFunctions}}"
    assert gnb_fanout["template"] == "gnb-unit"

    # Every gate/wait/remediate call inside a stack carries the namespace.
    for call in stack_template["steps"]:
        for step in call:
            params = [p["name"] for p in step["arguments"]["parameters"]]
            assert "nsCore" in params and "nsRan" in params, step["name"]

    # The stack chain keeps its waves: a serial wave costs 90-130 s of pod
    # start-up, but the step node serialises container creation and thrashes
    # under one large burst — the same 12 step pods finished at +507 s in a
    # single wave versus +401 s in waves of 8/3/1 (measured 2026-12-01).
    waves = [[step["name"] for step in call] for call in stack_template["steps"]]
    assert waves == [
        ["check-core"],
        ["fix-core"],
        ["settle-core"],
        ["gnb"],
        ["check-mininet"],
        ["fix-mininet"],
    ]

    # ... and the final assertion re-checks only what failed on a retry.
    assert_body = templates["assert-healthy"]["container"]["args"][0]
    assert 'scripts="${failing# }"' in assert_body


def _plan_with_argo(**argo) -> "addressing.AddressPlan":
    from runner import config as config_mod
    from tests.conftest import reference_config

    raw = reference_config()
    raw["argo"] = argo
    return addressing.build(config_mod.parse(raw))


def test_argo_cronworkflow_carries_the_configured_cadence() -> None:
    plan = _plan_with_argo(enabled=True, cron=True, schedule="*/15 * * * *")
    document = yaml.safe_load(argo_render.render_cronworkflow(plan))

    assert document["spec"]["schedules"] == ["*/15 * * * *"]
    # Only the cadence is generated; braking and retention stay hand-written.
    assert document["spec"]["concurrencyPolicy"] == "Forbid"
    assert document["spec"]["workflowSpec"]["workflowTemplateRef"]["name"] == "ka6g-ops"
    arguments = {
        p["name"]: p["value"]
        for p in document["spec"]["workflowSpec"]["arguments"]["parameters"]
    }
    assert arguments["dryRun"] == "false", "the loop must act, not just report"


def test_argo_cronworkflow_keeps_the_manifest_comments() -> None:
    """The manifest is patched as text: the schedule is data, the rest is rationale."""
    plan = _plan_with_argo(enabled=True, cron=True, schedule="@every 20m")
    text = argo_render.render_cronworkflow(plan)

    assert '- "@every 20m"' in text
    assert "# The reconcile loop." in text
    assert "=== THE SWITCH ===" in text
    assert "concurrencyPolicy: Forbid" in text
    # The old cadence must be replaced, not shadowed by a second list entry.
    # (The prose above `schedules:` mentions the old value on purpose, so match
    # the list item, not the bare expression.)
    assert '- "*/10 * * * *"' not in text


def test_argo_cronworkflow_is_rendered_only_when_the_loop_is_enabled() -> None:
    off = render_all(_plan_with_argo(enabled=True, cron=False))
    assert "argo/workflowtemplate-ops.yaml" in off
    assert "argo/cronworkflow-reconcile.yaml" not in off

    on = render_all(_plan_with_argo(enabled=True, cron=True))
    assert on["argo/cronworkflow-reconcile.yaml"].count("kind: CronWorkflow") == 1
