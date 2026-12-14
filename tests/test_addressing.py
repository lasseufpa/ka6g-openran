"""The derived plan must reproduce the reference deployment exactly.

These assertions are the safety net for the whole centralisation effort: if a
refactor changes an address, a route or a port that the live cluster depends on,
a test fails instead of the testbed.
"""

from __future__ import annotations

import pytest

from runner import addressing, config
from tests.conftest import ocudu_config

#: Hardware one radio needs.  It is a property of the RADIO, not the machine:
#: two gNBs on one node differ by `pf`/`vf_pci` and nothing else.
HW = {
    "pf": "ens1f0",
    "vf_pci": "0000:01:00.1",
    "sriov_resource": "openshift.io/ocududpdkresource",
}

MINIMAL = {
    "cluster": {"registry": "192.0.2.10:32000"},
    "nodes": {
        "wk00": {"cni_iface": "ens18"},
        "wk05": {"cni_iface": "eno1"},
    },
    "transport": {
        "enabled": True,
        "namespace": "tp-net",
        "node": "wk00",
        "topology": "ka6g-reference.json",
    },
    "cores": [
        {
            "id": "core1",
            "namespace": "core",
            "node": "wk00",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    ],
    "gnbs": [
        {
            "id": "gnb1",
            "namespace": "ran",
            "node": "wk05",
            "core": "core1",
            "attach": {"n2": "s1", "n3": "s2"},
            "ocudu": ocudu_config(),
            "radio": {"plmn": "00101", "tac": 1, "gnb_id": 411, "pci": 1, **HW},
        }
    ],
}


def test_reference_addresses_are_reproduced() -> None:
    plan = addressing.build(config.parse(MINIMAL))
    p = plan.pairs[0]

    # Core-side (172.21.0.0/16) — the values the charts carry today.
    assert p.amf_n2_ip == "172.21.6.94/22"
    assert p.upf_n3_ip == "172.21.8.95/22"
    assert p.gnb_direct_n2_ip == "172.21.6.96/22"
    assert p.gnb_direct_n3_ip == "172.21.8.96/22"
    assert p.mininet_n2_gw_ip == "172.21.6.200/22"
    assert p.mininet_n3_gw_ip == "172.21.8.200/22"

    # Emulated-access side (10.0.x).
    assert p.gnb_access_n2_ip == "10.0.2.92/24"
    assert p.gnb_access_n3_ip == "10.0.3.92/24"
    assert p.gnb_access_n2_gw == "10.0.2.254"
    assert p.gnb_access_n3_gw == "10.0.3.254"

    # Inside the fabric.
    assert p.gnb_amf_link_ip == "192.168.1.1/30"
    assert p.amf_gnb_link_ip == "192.168.1.2/30"
    assert p.gnb_upf_link_ip == "192.168.1.5/30"
    assert p.upf_gnb_link_ip == "192.168.1.6/30"
    assert p.vlan_n3 == 10

    # UE pools and ports.
    assert p.ue_pool_data == "10.45.0.0/16"
    assert p.ue_pool_ims == "10.46.0.0/16"
    assert p.webui_nodeport == 30002
    assert p.netconf_nodeport == 30831

    # Interface names on the Mininet pod keep the historical spelling.
    assert p.mn_if_n2_amf == "n2-amf"
    assert p.mn_if_n3_upf == "n3-upf"
    assert p.mn_if_n2_gnb == "n2-gnb"
    assert p.mn_if_n3_gnb == "n3-gnb"

    # Topology hosts keep the historical ids.
    assert (p.node_gnb, p.node_amf, p.node_upf) == ("h1", "h2", "h3")


def _two_pair_config() -> dict:
    cfg = {
        "cluster": {"registry": "192.0.2.10:32000"},
        "nodes": {
            "wk00": {"cni_iface": "ens18"},
            "wk05": {"cni_iface": "eno1"},
            "wk06": {"cni_iface": "eno1"},
        },
        "transport": {
            "enabled": True,
            "namespace": "tp-net",
            "node": "wk00",
            "topology": "ka6g-reference.json",
        },
        "cores": [
            {
                "id": "core1",
                "namespace": "core",
                "node": "wk00",
                "attach": {"amf": "s5", "upf": "s6"},
            },
            {
                "id": "core2",
                "namespace": "core-2",
                "node": "wk00",
                "attach": {"amf": "s5", "upf": "s6"},
            },
        ],
        "gnbs": [
            {
                "id": "gnb1",
                "namespace": "ran",
                "node": "wk05",
                "core": "core1",
                "attach": {"n2": "s1", "n3": "s2"},
                "ocudu": ocudu_config(),
                "radio": {"plmn": "00101", "tac": 1, "gnb_id": 411, "pci": 1, **HW},
            },
            {
                "id": "gnb2",
                "namespace": "ran-2",
                "node": "wk06",
                "core": "core2",
                "attach": {"n2": "s1", "n3": "s2"},
                "ocudu": ocudu_config(),
                "radio": {
                    "plmn": "00102",
                    "tac": 2,
                    "gnb_id": 412,
                    "pci": 2,
                    **HW,
                    "vf_pci": "0000:01:00.2",
                },
            },
        ],
    }
    return cfg


def test_second_pair_gets_the_next_two_blocks() -> None:
    plan = addressing.build(config.parse(_two_pair_config()))
    first, second = plan.pairs

    assert first.n2_block == "172.21.4.0/22"
    assert first.n3_block == "172.21.8.0/22"

    # One UPF per core means two blocks per pair, so pair 2 continues at 12/16.
    assert second.n2_block == "172.21.12.0/22"
    assert second.n3_block == "172.21.16.0/22"
    assert second.amf_n2_ip == "172.21.14.94/22"
    assert second.upf_n3_ip == "172.21.16.95/22"


def test_pairs_are_isolated_at_every_layer() -> None:
    plan = addressing.build(config.parse(_two_pair_config()))
    first, second = plan.pairs

    # Each pair enters the emulated fabric at its own switch-side subnet ...
    assert first.n2_access_net != second.n2_access_net
    assert first.n3_access_net != second.n3_access_net
    # ... with its own VLANs and its own link block ...
    assert first.vlan_n3 != second.vlan_n3
    assert first.link_net != second.link_net
    # ... its own UE pools (they share the host network) ...
    assert first.ue_pool_data != second.ue_pool_data
    # ... its own NodePorts ...
    assert first.webui_nodeport != second.webui_nodeport
    assert first.netconf_nodeport != second.netconf_nodeport
    # ... and its own topology node ids.
    assert {first.node_gnb, first.node_amf, first.node_upf}.isdisjoint(
        {second.node_gnb, second.node_amf, second.node_upf}
    )


def test_interface_names_are_suffixed_after_the_first_pair() -> None:
    plan = addressing.build(config.parse(_two_pair_config()))
    second = plan.pairs[1]
    assert second.mn_if_n2_amf == "n2-amf-2"
    assert second.mn_if_n3_upf == "n3-upf-2"
    assert second.mn_if_n2_gnb == "n2-gnb-2"


def test_direct_mode_still_allocates_core_side_addresses() -> None:
    cfg = _two_pair_config()
    cfg["transport"] = {"enabled": False}
    plan = addressing.build(config.parse(cfg))
    p = plan.pairs[0]

    # No fabric, but the core and gNB still need N2/N3 IPs.
    assert p.amf_n2_ip == "172.21.6.94/22"
    assert p.gnb_direct_n2_ip == "172.21.6.96/22"
    assert plan.uses_transport is False


def _direct_two_radio_config() -> dict:
    """Two radios on ONE core, no fabric: both need a core-side address."""
    from tests.conftest import shared_core_config

    cfg = shared_core_config()
    cfg["transport"] = {"enabled": False}
    return cfg


def test_direct_host_start_moves_the_gnbs_inside_their_core_block() -> None:
    """A core may move its direct-mode gNB addresses away from .96/.97.

    The core's subnets are not necessarily empty: a machine left running on the
    site's L2 (another testbed, a physical gNB) can already own an address
    there, and nothing inside the cluster can see it.  A duplicate N2 address
    makes Open5GS refuse the second NG Setup from that address, so the gNB never
    attaches -- moving the start is the supported way out.
    """
    cfg = _direct_two_radio_config()
    cfg["cores"][0]["direct_host_start"] = 120
    plan = addressing.build(config.parse(cfg))

    # Sequential, distinct, and still inside the core's own /22.
    assert [p.gnb_direct_n2_ip for p in plan.pairs] == [
        "172.21.6.120/22",
        "172.21.6.121/22",
    ]
    assert [p.gnb_direct_n3_ip for p in plan.pairs] == [
        "172.21.8.120/22",
        "172.21.8.121/22",
    ]
    # The core keeps its own addresses.
    assert plan.pairs[0].amf_n2_ip == "172.21.6.94/22"
    assert plan.pairs[0].upf_n3_ip == "172.21.8.95/22"


def test_direct_host_start_defaults_to_the_historic_offset() -> None:
    cfg = _direct_two_radio_config()
    assert "direct_host_start" not in cfg["cores"][0]
    plan = addressing.build(config.parse(cfg))

    assert [p.gnb_direct_n2_ip for p in plan.pairs] == [
        "172.21.6.96/22",
        "172.21.6.97/22",
    ]


@pytest.mark.parametrize(
    "start, expected",
    [
        # Would hand a gNB an address the core itself uses.
        (94, "must be greater than the AMF"),
        (95, "must be greater than the AMF"),
        # Two radios, and only 199 is left before the transport gateway.
        (199, "leaves only"),
    ],
)
def test_direct_host_start_is_validated(start, expected) -> None:
    cfg = _direct_two_radio_config()
    cfg["cores"][0]["direct_host_start"] = start

    with pytest.raises(config.ConfigError) as excinfo:
        addressing.build(config.parse(cfg))

    assert expected in str(excinfo.value)


def test_direct_host_start_must_be_an_integer() -> None:
    cfg = _direct_two_radio_config()
    cfg["cores"][0]["direct_host_start"] = "low"

    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)

    assert "direct_host_start" in str(excinfo.value)


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (lambda c: c["gnbs"][0].update(core="core9"), "does not match any cores[].id"),
        (lambda c: c["gnbs"][0].update(node="nope"), "is not declared under `nodes:`"),
        (
            lambda c: c["gnbs"][0]["radio"].pop("vf_pci"),
            "radio.vf_pci: required",
        ),
        (
            lambda c: c["gnbs"][0]["radio"].pop("pf"),
            "radio.pf: required",
        ),
        (
            # Two radios on one node are fine now, but not on the same VF: both
            # would bind the same PCI address.
            lambda c: c["gnbs"].append(dict(c["gnbs"][0], id="gnb2", namespace="ran-2")),
            "is already bound by 'gnb1' on wk05",
        ),
        (
            # `transport: true` was the old "use the fabric" switch; without
            # `attach` there is no switch to name, and guessing one is not an
            # option.
            lambda c: (
                c["cores"][0].pop("attach"),
                c["cores"][0].update(transport=True),
            ),
            "does not say where it attaches",
        ),
    ],
)
def test_invalid_configs_are_rejected(mutate, expected) -> None:
    cfg = _two_pair_config()
    cfg["gnbs"] = cfg["gnbs"][:1]
    cfg["cores"] = cfg["cores"][:1]
    mutate(cfg)
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert expected in str(excinfo.value)


def test_unknown_key_is_rejected() -> None:
    cfg = _two_pair_config()
    cfg["gnbs"][0]["radio"]["nonsense"] = 1
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "unknown key" in str(excinfo.value)


def test_ccc_is_ordered_after_kpm() -> None:
    cfg = _two_pair_config()
    cfg["xapps"] = ["ccc", "kpm"]
    parsed = config.parse(cfg)
    assert parsed.xapps == ("kpm", "ccc")


# --------------------------------------------------------------------------- #
# gNB selectors: kind / split / radio.frontend
# --------------------------------------------------------------------------- #


def test_gnb_selectors_default_to_the_current_deployment() -> None:
    cfg = _two_pair_config()
    cfg["gnbs"] = cfg["gnbs"][:1]
    cfg["cores"] = cfg["cores"][:1]
    gnb = config.parse(cfg).gnbs[0]
    assert (gnb.kind, gnb.split, gnb.radio.frontend) == (
        config.GnbKind.OCUDU,
        config.GnbSplit.MONOLITHIC,
        config.RadioFrontend.ORAN,
    )


def test_gnb_selectors_are_read_from_the_config() -> None:
    cfg = _two_pair_config()
    cfg["gnbs"] = cfg["gnbs"][:1]
    cfg["cores"] = cfg["cores"][:1]
    cfg["gnbs"][0].update(kind="OCUDU", split="Monolithic")
    cfg["gnbs"][0]["radio"]["frontend"] = "ORAN"
    gnb = config.parse(cfg).gnbs[0]
    # Case is normalised, so a hand-typed value cannot fail on capitalisation.
    assert gnb.kind is config.GnbKind.OCUDU
    assert gnb.radio.frontend is config.RadioFrontend.ORAN


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            lambda g: g.update(kind="oai"),
            "kind: 'oai' is recognised but not implemented yet",
        ),
        (
            lambda g: g["radio"].update(frontend="usrp"),
            "radio.frontend: 'usrp' is recognised but not implemented yet",
        ),
        (
            lambda g: g.update(kind="ericsson"),
            "kind: 'ericsson' is not one of: oai, ocudu, ueransim",
        ),
        (lambda g: g.update(kind=""), "kind: expected a string"),
    ],
)
def test_gnb_selector_values_are_checked(mutate, expected) -> None:
    """A typo and a reserved value must not look the same to the user."""
    cfg = _two_pair_config()
    cfg["gnbs"] = cfg["gnbs"][:1]
    cfg["cores"] = cfg["cores"][:1]
    mutate(cfg["gnbs"][0])
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert expected in str(excinfo.value)


def test_supported_sets_name_what_is_implemented() -> None:
    """The rendable set is the single source of truth the error messages use."""
    assert config.SUPPORTED_GNB_KINDS == (
        config.GnbKind.OCUDU,
        config.GnbKind.UERANSIM,
    )
    assert config.SUPPORTED_GNB_SPLITS == (
        config.GnbSplit.MONOLITHIC,
        config.GnbSplit.CU_DU,
    )
    assert config.SUPPORTED_RADIO_FRONTENDS == (config.RadioFrontend.ORAN,)


# --------------------------------------------------------------------------- #
# nori: the optional ns-3 radio
# --------------------------------------------------------------------------- #


def test_nori_defaults_to_disabled() -> None:
    cfg = _two_pair_config()
    cfg.pop("nori", None)
    nori = config.parse(cfg).nori
    assert (nori.enabled, nori.namespace, nori.node) == (False, "ran", None)
    # The default invocation is data, so `plan` can show what would be run.
    assert nori.command == config.DEFAULT_NORI_COMMAND
    assert nori.args == config.DEFAULT_NORI_ARGS


def test_nori_is_read_from_the_config() -> None:
    cfg = _two_pair_config()
    cfg["nori"] = {
        "enabled": True,
        "namespace": "ran",
        "node": "wk00",
        "command": ["/bin/bash"],
        "args": ["-c", "./ns3 run nori-sample -- --simTime=5"],
    }
    nori = config.parse(cfg).nori
    assert (nori.enabled, nori.node) == (True, "wk00")
    assert nori.args == ("-c", "./ns3 run nori-sample -- --simTime=5")


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        ({"enabled": True}, "nori.node: required"),
        ({"enabled": True, "node": "nowhere"}, "nori.node: 'nowhere' is not declared"),
        ({"enabled": True, "node": "wk00", "sim_seconds": 10}, "unknown key"),
        ({"enabled": True, "node": "wk00", "command": []}, "non-empty list"),
        ({"enabled": True, "node": "wk00", "args": [""]}, "expected a non-empty string"),
        ({"enabled": True, "node": "wk00", "args": "-c"}, "non-empty list"),
        (
            {"enabled": True, "node": "wk00", "namespace": "ricplt"},
            "reserved for a singleton component",
        ),
        ({"enabled": True, "node": "wk00", "radio": "x"}, "unknown key"),
    ],
)
def test_invalid_nori_section_is_rejected(section, expected) -> None:
    cfg = _two_pair_config()
    cfg["nori"] = section
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert expected in str(excinfo.value)


@pytest.mark.parametrize(
    "flag", ["--ipE2TermRic=10.0.0.1", "--ipE2TermRicPort=36421", "--ipE2TermRic"]
)
def test_e2_flags_are_rejected_in_nori_args(flag) -> None:
    """A literal here would survive an apply and point at a dead ClusterIP."""
    cfg = _two_pair_config()
    cfg["nori"] = {"enabled": True, "node": "wk00", "args": ["-c", f"run {flag}"]}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "appended from the RIC Service ClusterIP" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# cores[].control_node / cores[].upf_node: placement is stated, never inferred
# --------------------------------------------------------------------------- #


def test_upf_node_defaults_to_the_control_node() -> None:
    """One `control_node` means the whole core in one place."""
    cfg = _two_pair_config()
    cfg["cores"] = [
        {
            "id": "core1",
            "namespace": "core",
            "control_node": "wk00",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    ]
    cfg["gnbs"] = cfg["gnbs"][:1]
    core = config.parse(cfg).cores[0]
    assert core.control_node == "wk00"
    assert core.upf_node == "wk00"


def test_upf_node_can_be_placed_separately() -> None:
    cfg = _two_pair_config()
    cfg["cores"] = [
        {
            "id": "core1",
            "namespace": "core",
            "control_node": "wk00",
            "upf_node": "wk05",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    ]
    cfg["gnbs"] = cfg["gnbs"][:1]
    core = config.parse(cfg).cores[0]
    assert (core.control_node, core.upf_node) == ("wk00", "wk05")


def test_old_node_key_is_still_accepted_as_control_node() -> None:
    cfg = _two_pair_config()
    cfg["cores"] = [
        {
            "id": "core1",
            "namespace": "core",
            "node": "wk00",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    ]
    cfg["gnbs"] = cfg["gnbs"][:1]
    core = config.parse(cfg).cores[0]
    assert core.control_node == "wk00" and core.upf_node == "wk00"


def test_node_and_control_node_together_are_rejected() -> None:
    cfg = _two_pair_config()
    cfg["cores"] = [
        {
            "id": "core1",
            "namespace": "core",
            "node": "wk00",
            "control_node": "wk05",
        }
    ]
    cfg["gnbs"] = cfg["gnbs"][:1]
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "old name of `control_node`" in str(excinfo.value)


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda c: c["cores"][0].pop("node"), "control_node: required"),
        (lambda c: c["cores"][0].update(upf_node="nowhere"), "upf_node: 'nowhere' is not declared"),
        (
            lambda c: (c["cores"][0].pop("node"), c["cores"][0].update(control_node="nowhere")),
            "control_node: 'nowhere' is not declared",
        ),
    ],
)
def test_invalid_core_placement_is_rejected(mutate, expected) -> None:
    cfg = _two_pair_config()
    cfg["cores"] = [
        {
            "id": "core1",
            "namespace": "core",
            "node": "wk00",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    ]
    cfg["gnbs"] = cfg["gnbs"][:1]
    mutate(cfg)
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert expected in str(excinfo.value)


def test_direct_mode_upf_on_another_node_warns() -> None:
    """No transport means no router: the UPF and the radio need one L2 domain."""
    cfg = _two_pair_config()
    cfg["transport"] = {"enabled": False}
    cfg["cores"] = [
        {
            "id": "core1",
            "namespace": "core",
            "control_node": "wk00",
            "upf_node": "wk00",  # the gNB is on wk05
        }
    ]
    cfg["gnbs"] = cfg["gnbs"][:1]
    warnings = config.parse(cfg).warnings
    assert any("direct mode" in w and "L2 domain" in w for w in warnings)


def test_transport_mode_does_not_warn_about_a_separate_upf_node() -> None:
    cfg = _two_pair_config()
    cfg["cores"] = [
        {
            "id": "core1",
            "namespace": "core",
            "control_node": "wk00",
            "upf_node": "wk00",
            "attach": {"amf": "s5", "upf": "s6"},
        }
    ]
    cfg["gnbs"] = cfg["gnbs"][:1]
    assert not [w for w in config.parse(cfg).warnings if "direct mode" in w]


# --------------------------------------------------------------------------- #
# argo.schedule: the reconcile cadence is config, not a constant in a manifest
# --------------------------------------------------------------------------- #


def test_argo_schedule_defaults_to_ten_minutes() -> None:
    cfg = _two_pair_config()
    cfg.pop("argo", None)
    assert config.parse(cfg).argo_schedule == config.DEFAULT_ARGO_SCHEDULE

    cfg["argo"] = {"cron": True}
    assert config.parse(cfg).argo_schedule == "*/10 * * * *"


def test_argo_schedule_is_read_from_the_config() -> None:
    cfg = _two_pair_config()
    cfg["argo"] = {"enabled": True, "cron": True, "schedule": "*/15 * * * *"}
    assert config.parse(cfg).argo_schedule == "*/15 * * * *"


@pytest.mark.parametrize("schedule", ["@hourly", "@every 30m", "@every 1h30m"])
def test_argo_schedule_accepts_cron_descriptors(schedule) -> None:
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": schedule}
    assert config.parse(cfg).argo_schedule == schedule


@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        ("*/10 * * *", "needs exactly 5"),
        ("*/10 * *", "needs exactly 5"),
        ("*/10 * * * * *", "needs exactly 5"),
        ("every ten minutes", "needs exactly 5"),
        ("*/10 * * * &", "not a valid cron field"),
        ("@fortnightly", "not a cron descriptor"),
        ("@every soon", "not a cron descriptor"),
        ("", "expected a non-empty string"),
        (600, "expected a non-empty string"),
    ],
)
def test_invalid_argo_schedule_is_rejected(schedule, expected) -> None:
    """kubectl accepts a malformed schedule; the CronWorkflow then never fires."""
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": schedule}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert expected in str(excinfo.value)
    assert "argo.schedule" in str(excinfo.value)


def test_cadence_shorter_than_a_run_warns() -> None:
    """A tick below the 540 s run ceiling only makes the next tick be skipped."""
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": "*/5 * * * *"}
    warnings = config.parse(cfg).warnings
    assert any("argo.schedule" in w and "concurrencyPolicy" in w for w in warnings)


def test_ten_minute_cadence_does_not_warn() -> None:
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": "*/10 * * * *"}
    assert not [w for w in config.parse(cfg).warnings if "argo.schedule" in w]


# --------------------------------------------------------------------------- #
# argo.deadline_seconds: the per-run ceiling, tied to the tick
# --------------------------------------------------------------------------- #


def test_deadline_defaults_to_the_historic_ceiling() -> None:
    cfg = _two_pair_config()
    cfg.pop("argo", None)
    assert config.parse(cfg).argo_deadline_seconds == 540


def test_deadline_is_read_from_the_config() -> None:
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": "*/15 * * * *", "deadline_seconds": 780}
    assert config.parse(cfg).argo_deadline_seconds == 780


@pytest.mark.parametrize("deadline", [30, 0, -1, "600", 600.5, True])
def test_invalid_deadline_is_rejected(deadline) -> None:
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "deadline_seconds": deadline}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(cfg)
    assert "argo.deadline_seconds" in str(excinfo.value)


def test_deadline_at_or_beyond_the_tick_warns() -> None:
    """With concurrencyPolicy: Forbid, a run longer than its tick skips the next one."""
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": "*/10 * * * *", "deadline_seconds": 600}
    warnings = config.parse(cfg).warnings
    assert any("the next tick would be skipped" in w for w in warnings)


def test_deadline_with_little_slack_warns() -> None:
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": "*/15 * * * *", "deadline_seconds": 870}
    warnings = config.parse(cfg).warnings
    assert any("leaves only 30s before the next tick" in w for w in warnings)


def test_compatible_deadline_and_tick_do_not_warn() -> None:
    cfg = _two_pair_config()
    cfg["argo"] = {"cron": True, "schedule": "*/15 * * * *", "deadline_seconds": 780}
    assert not [w for w in config.parse(cfg).warnings if "argo.deadline" in w]



def test_access_ip_defaults_to_registry_host() -> None:
    parsed = config.parse(MINIMAL)
    assert parsed.cluster.access_ip == "192.0.2.10"
