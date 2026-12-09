"""A gNB that reaches the core over the pod network (`n2n3: pod-net`).

The historic mode gives the gNB a static address on the core's own L2, through a
macvlan NAD on the node's NIC. That couples N2/N3 to a host interface, burns an
address out of the core's blocks, and — because the site's L2 is shared — it can
be squatted by a machine that is not in the cluster at all (the 2026-12-07
incident: two foreign UERANSIM gNBs at 172.21.6.96/.97).

`pod-net` removes all three: the gNB dials a PINNED ClusterIP published by the
core's chart, takes no address from the core's blocks, and attaches no NAD.

These tests pin the properties that make that safe, and — as importantly — that
the default (`core-l2`) is untouched.
"""

from __future__ import annotations

import pytest
import yaml

from runner import addressing, config
from runner.render import core as core_render
from runner.render import gnb as gnb_render
from tests.conftest import reference_config

N2_SVC = "10.233.50.94"
N3_SVC = "10.233.50.95"


def _cfg(*, mode: str | None = "pod-net", service_ips: bool = True) -> dict:
    """A direct (no fabric) single-gNB scenario, optionally on the pod network."""
    cfg = reference_config()
    cfg["transport"] = {"enabled": False}
    cfg["cores"][0].pop("attach", None)
    cfg["gnbs"][0].pop("attach", None)
    if service_ips:
        cfg["cores"][0]["n2_service_ip"] = N2_SVC
        cfg["cores"][0]["n3_service_ip"] = N3_SVC
    if mode is not None:
        cfg["gnbs"][0]["n2n3"] = mode
    return cfg


def _plan(cfg: dict) -> addressing.AddressPlan:
    return addressing.build(config.parse(cfg))


def test_a_pod_net_gnb_takes_no_address_from_the_core_blocks() -> None:
    pair = _plan(_cfg()).pairs[0]

    assert pair.uses_pod_network is True
    assert pair.needs_core_nad is False
    assert pair.gnb_direct_n2_ip is None
    assert pair.gnb_direct_n3_ip is None
    # Nothing in the collision report either: there is no address to collide on.
    rows = [label for label, _ in addressing._static_addresses(_plan(_cfg()))]
    assert not any("(direct)" in label for label in rows)


def test_a_pod_net_gnb_dials_the_rendezvous() -> None:
    plan = _plan(_cfg())
    pair = plan.pairs[0]
    assert pair.amf_target == N2_SVC
    assert pair.upf_target == N3_SVC

    # The core keeps its own L2 address for the core-L2 gNBs it may still serve.
    assert pair.amf_n2_ip == "172.21.6.94/22"


def test_a_pod_net_gnb_attaches_no_nad_and_carries_no_multus_annotation() -> None:
    plan = _plan(_cfg())
    pair = plan.pairs[0]

    assert gnb_render.render_nads(plan, pair) == []
    values = gnb_render.render(plan, pair)
    # Explicitly None, not absent: the chart's own values carry the annotation
    # and Helm merges the layers, so `null` is what deletes it.
    assert values["podAnnotations"] is None
    # The radio still gets its VF: only N2/N3 changed.
    assert values["sriovConfig"]["enabled"] is True


def test_the_generated_config_dials_the_rendezvous() -> None:
    """Both paths must agree: the non-O1 config file and the O1 datastore."""
    plan = _plan(_cfg())
    pair = plan.pairs[0]
    values = gnb_render.render(plan, pair)

    config_text = "\n".join(values["config"].values())
    assert f"addr: {N2_SVC}" in config_text
    assert "addr: 172.21.6.94" not in config_text

    o1 = "\n".join(values["o1Config"].values())
    assert f"<remoteAddress>{N2_SVC}</remoteAddress>" in o1


def test_the_core_chart_is_given_the_rendezvous() -> None:
    plan = _plan(_cfg())
    values = core_render.render(plan, plan.cores[0])
    assert values["multus"]["amf"]["serviceIp"] == N2_SVC
    assert values["multus"]["upf"]["serviceIp"] == N3_SVC
    # ... and it still renders its own L2 NAD, for anyone still on it.
    assert values["multus"]["amf"]["ipAdd"] == "172.21.6.94"


def test_gtp_u_binds_where_the_radios_can_reach_it() -> None:
    """N3 is not dialled: the SMF hands the radios the UPF's own GTP-U address.

    That address is whatever the UPF bound to, so unlike N2 it cannot be pinned
    to a ClusterIP — and `0.0.0.0` (which is fine for N2, where the radio is the
    one dialling) would be advertised to the radios and route nowhere.
    """
    pod_net = core_render.render(_plan(_cfg()), _plan(_cfg()).cores[0])
    assert pod_net["open5gs"]["upf"]["config"]["upf"]["gtpu"]["dev"] == "eth0"

    core_l2 = _plan(_cfg(mode=None, service_ips=False))
    assert core_render.render(core_l2, core_l2.cores[0])["open5gs"]["upf"][
        "config"
    ]["upf"]["gtpu"]["dev"] == "n3"


def test_core_l2_remains_the_default() -> None:
    plan = _plan(_cfg(mode=None, service_ips=False))
    pair = plan.pairs[0]
    assert pair.uses_pod_network is False
    assert pair.gnb_direct_n2_ip == "172.21.6.96/22"
    assert pair.amf_target == "172.21.6.94"


def test_pod_net_without_a_rendezvous_is_refused() -> None:
    with pytest.raises(config.ConfigError) as excinfo:
        _plan(_cfg(service_ips=False))
    assert "declares no n2_service_ip" in str(excinfo.value)


def test_pod_net_cannot_be_combined_with_the_fabric() -> None:
    """Forwarding through the emulated network needs the NAD by construction."""
    cfg = reference_config()
    cfg["cores"][0]["n2_service_ip"] = N2_SVC
    cfg["cores"][0]["n3_service_ip"] = N3_SVC
    cfg["gnbs"][0]["n2n3"] = "pod-net"  # its `attach` still names a switch

    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "'pod-net' is only for DIRECT planes" in str(excinfo.value)


def test_pod_net_is_only_implemented_where_it_is() -> None:
    cfg = _cfg()
    node = cfg["gnbs"][0].pop("node")
    cfg["gnbs"][0]["split"] = "cu-du"
    cfg["gnbs"][0]["nodes"] = {"cu": node, "du": node}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "not implemented yet" in str(excinfo.value)


def test_an_unknown_mode_is_a_typo_not_a_silent_default() -> None:
    cfg = _cfg()
    cfg["gnbs"][0]["n2n3"] = "podnet"
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "is not one of" in str(excinfo.value)


def test_the_chart_renders_the_rendezvous_only_when_pinned() -> None:
    """The Service is additive: without an address the chart renders no Service."""
    chart = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "core-helm-charts" / "open5gs" / "open5gs" / "values.yaml"
    )
    values = yaml.safe_load(chart.read_text(encoding="utf-8"))
    assert values["multus"]["amf"]["serviceIp"] == ""
    assert values["multus"]["upf"]["serviceIp"] == ""
