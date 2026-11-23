"""PTP synchronisation: declared on the NIC it belongs to.

The property that matters: the radio's clock is locked *before* the gNB starts,
on the right interface, with the site's PTP domain.  A cell that comes up on a
free-running clock carries no traffic and looks like a fronthaul fault, so this
step must fail loudly instead.

PTP is a property of an INTERFACE -- each PTP-capable NIC has its own PHC -- so
the settings live in ``nics.<iface>.ptp`` and the interface is the key.  There is
no separate ``ptp_iface`` to keep in sync.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from runner import addressing, config
from runner.render import nic, ptp
from runner.render import render_all
from runner.steps import build_deploy, build_destroy
from tests.conftest import RADIO_PF, reference_config


def _plan(**ptp_block):
    """The reference deployment with PTP declared on its radio NIC."""
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {RADIO_PF: {"ptp": ptp_block or {}}}
    return addressing.build(config.parse(raw))


def _target(plan, node: str = "ka6g-dev-wk05") -> ptp.PtpTarget:
    return next(t for t in ptp.targets(plan) if t.node == node)


def reference_config_with(nics: dict) -> dict:
    """The reference deployment with the radio node's NIC blocks replaced."""
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = nics
    return raw


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #


def test_ptp_is_optional() -> None:
    plan = addressing.build(config.parse(reference_config()))

    assert list(ptp.targets(plan)) == []


def test_declaring_ptp_on_a_nic_makes_it_a_ptp_port() -> None:
    facts = _plan().testbed.nodes["ka6g-dev-wk05"]

    assert facts.nics[RADIO_PF].ptp is not None
    assert _target(_plan()).interfaces == (RADIO_PF,)


def test_defaults_reproduce_the_reference_deployment() -> None:
    settings = _plan().testbed.nodes["ka6g-dev-wk05"].nics[RADIO_PF].ptp

    assert (settings.domain, settings.transport) == (24, "L2")
    assert settings.profile == "G.8275.x"
    assert settings.offset_limit_ns == 25
    assert settings.ntp_assist is False


def test_the_transport_is_canonicalised() -> None:
    """The chart writes this verbatim into linuxptp.cfg."""
    settings = _plan(transport="udpv4").testbed.nodes["ka6g-dev-wk05"].nics[
        RADIO_PF
    ].ptp

    assert settings.transport == "UDPv4"


def test_the_retired_node_level_keys_point_at_the_nic_block() -> None:
    for retired in ("ptp", "ptp_iface"):
        raw = reference_config()
        raw["nodes"]["ka6g-dev-wk05"][retired] = {} if retired == "ptp" else "eth0"
        with pytest.raises(config.ConfigError) as excinfo:
            config.parse(raw)

        assert "nics.<interface>.ptp" in str(excinfo.value)


def test_several_ptp_nics_come_from_several_blocks() -> None:
    """The chart splits `;` into one `-i` per interface, for one ptp4l."""
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {
        RADIO_PF: {"ptp": {}},
        "enp24s0f1np1": {"ptp": {}},
    }
    plan = addressing.build(config.parse(raw))
    target = _target(plan)

    assert target.interfaces == (RADIO_PF, "enp24s0f1np1")
    assert ptp.values(target)["interfaceNameList"] == f"{RADIO_PF};enp24s0f1np1"


def test_several_ptp_nics_warn_about_the_first_phc_only() -> None:
    """Chart behaviour: one linuxptp.cfg, and phc2sys takes interface #1."""
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {
        RADIO_PF: {"ptp": {}},
        "enp24s0f1np1": {"ptp": {}},
    }
    warnings = config.parse(raw).warnings

    assert any(
        f"phc2sys will discipline only the first ({RADIO_PF})" in w for w in warnings
    )


def test_two_ptp_nics_must_agree_on_the_profile() -> None:
    """One release renders one linuxptp.cfg, so two domains cannot be honoured."""
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {
        RADIO_PF: {"ptp": {"domain": 24}},
        "enp24s0f1np1": {"ptp": {"domain": 30}},
    }
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)

    assert "single PTP configuration" in str(excinfo.value)
    assert "ptp.domain" in str(excinfo.value)


def test_the_management_nic_cannot_be_a_ptp_port() -> None:
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {"eno1": {"ptp": {}}}  # = cni_iface
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)

    assert "management NIC" in str(excinfo.value)


def test_a_node_without_a_gnb_only_warns() -> None:
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk00"]["nics"] = {"ens19": {"ptp": {}}}
    warnings = config.parse(raw).warnings

    assert any(
        "nics[].ptp: declared but no gNB runs on ka6g-dev-wk00" in w for w in warnings
    )


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        ({"transport": "foo"}, "not one of L2"),
        ({"domain": 200}, "out of range (0..127)"),
        ({"offset_limit_ns": 0}, "must be > 0"),
        ({"ntp_assist": "yes"}, "expected true or false"),
        ({"iface": "x"}, "unknown key"),
        ({"role": "grandmaster"}, "not one of receiver, transmitter"),
        ({"clock_class": 6}, "a receiver announces nothing"),
        # A transmitter is the clock, so there is no offsetFromMaster to compare.
        ({"role": "transmitter", "offset_limit_ns": 25}, "only a receiver has"),
        # 248 is ptp4l's default and is the standard's "slave-only" class.
        ({"role": "transmitter", "clock_class": 248}, "slave-only"),
        ({"role": "transmitter", "clock_class": 200}, "slave-only"),
    ],
)
def test_invalid_ptp_blocks_are_rejected(block, expected) -> None:
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {RADIO_PF: {"ptp": block}}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)

    assert expected in str(excinfo.value)


# --------------------------------------------------------------------------- #
# rendered values
# --------------------------------------------------------------------------- #


def test_values_place_the_pod_and_name_it_uniquely() -> None:
    values = ptp.values(_target(_plan()))

    assert values["nodeSelector"] == {"kubernetes.io/hostname": "ka6g-dev-wk05"}
    assert values["interfaceNameList"] == RADIO_PF
    # One release per node in one namespace: the object names must differ or the
    # second install fails on an existing DaemonSet.
    assert values["nameOverride"] == values["fullnameOverride"] == "ptp-ka6g-dev-wk05"


def test_values_carry_the_protocol_knobs() -> None:
    values = ptp.values(
        _target(_plan(domain=30, transport="udpv4", profile="G.8265.1"))
    )

    # Directly under `config`: that is the path templates/configmap.yml reads.
    # A nested `config.config` renders, deploys, and is silently ignored -- so
    # the regression is worth an explicit assertion.
    cfg = values["config"]
    assert cfg["domainNumber"] == "30"
    assert cfg["network_transport"] == "UDPv4"
    assert cfg["dataset_comparison"] == "G.8265.1"
    assert "config" not in cfg


def test_a_receiver_says_so_in_the_config() -> None:
    """Stated rather than inherited: a node flipping role must not depend on it."""
    cfg = ptp.values(_target(_plan()))["config"]

    assert cfg["serverOnly"] == "0"
    assert "clockClass" not in cfg


def test_a_transmitter_announces_itself() -> None:
    cfg = ptp.values(_target(_plan(role="transmitter", ntp_assist=True)))["config"]

    # serverOnly: never accept an announce, always send one.  clientOnly would
    # forbid the transmitting role outright.
    assert cfg["serverOnly"] == "1"
    assert cfg["clientOnly"] == "0"
    # 6 = primary reference.  248 (ptp4l's default) is the standard's
    # "slave-only" class, and a receiver is entitled to ignore an announce that
    # carries it.
    assert cfg["clockClass"] == "6"


def test_a_transmitter_takes_its_clock_class_from_the_config() -> None:
    cfg = ptp.values(_target(_plan(role="transmitter", clock_class=13)))["config"]

    assert cfg["clockClass"] == "13"


def test_a_transmitter_has_no_offset_to_check_so_the_probes_go_off() -> None:
    """They watch the receiver's offset; on, the pod never becomes Ready."""
    values = ptp.values(_target(_plan(role="transmitter")))

    for probe in ("livenessProbe", "startupProbe", "readinessProbe"):
        assert values[probe] == {"enabled": False}
    # offsetLimitNs only feeds the health file, which a transmitter never writes.
    assert "ptp4l" not in values


def test_a_receiver_keeps_its_probes_and_its_offset_limit() -> None:
    values = ptp.values(_target(_plan(offset_limit_ns=50, ntp_assist=True)))

    assert values["ptp4l"] == {"offsetLimitNs": 50}
    assert "readinessProbe" not in values


def test_a_transmitter_without_a_time_source_is_warned_about() -> None:
    """An elected transmitter on a free-running PHC drags the RU with it."""
    warnings = config.parse(
        reference_config_with({RADIO_PF: {"ptp": {"role": "transmitter"}}})
    ).warnings

    assert any("role transmitter with no time source" in w for w in warnings)


def test_a_transmitter_with_ntp_assist_is_not_warned_about() -> None:
    parsed = config.parse(
        reference_config_with(
            {RADIO_PF: {"ptp": {"role": "transmitter", "ntp_assist": True}}}
        )
    )

    assert not any("no time source" in w for w in parsed.warnings)


def test_two_ptp_nics_must_agree_on_the_role() -> None:
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {
        RADIO_PF: {"ptp": {"role": "transmitter"}},
        "enp24s0f1np1": {"ptp": {}},
    }
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)

    assert "single PTP configuration" in str(excinfo.value)


def test_values_carry_the_health_threshold_and_ntp_assist() -> None:
    values = ptp.values(_target(_plan(offset_limit_ns=50, ntp_assist=True)))

    assert values["ptp4l"]["offsetLimitNs"] == 50
    assert values["ntp"]["enabled"] is True


def test_two_nodes_get_two_releases_and_two_artifacts() -> None:
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {RADIO_PF: {"ptp": {}}}
    raw["nodes"]["ka6g-dev-wk06"] = {
        "cni_iface": "eno1",
        "nics": {"enp24s0f1np1": {"ptp": {"domain": 30}}},
    }
    raw["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "ka6g-dev-wk06",
            "core": "core1",
            "attach": {"n2": "s1", "n3": "s2"},
            "radio": {
                "plmn": "00101",
                "tac": 1,
                "gnb_id": 412,
                "pci": 2,
                "pf": "enp24s0f1np1",
                "vf_pci": "0000:17:06.2",
                "sriov_resource": "openshift.io/ocududpdkresource",
            },
        }
    )
    plan = addressing.build(config.parse(raw))

    artifacts = [k for k in render_all(plan) if k.startswith("ptp/")]
    assert artifacts == [
        "ptp/ka6g-dev-wk05/values.yaml",
        "ptp/ka6g-dev-wk06/values.yaml",
    ]
    assert sorted(t.name for t in ptp.targets(plan)) == [
        "ptp-ka6g-dev-wk05",
        "ptp-ka6g-dev-wk06",
    ]
    # Each node synchronises over its own NIC.
    assert _target(plan, "ka6g-dev-wk06").interfaces == ("enp24s0f1np1",)


def test_a_ptp_only_nic_does_not_get_a_nic_prep_daemonset() -> None:
    """Nothing to converge on that interface, so no pod should be deployed."""
    assert [t.pf for t in nic.targets(_plan())] == []


def test_a_nic_can_have_both_jobs() -> None:
    raw = reference_config()
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {
        RADIO_PF: {"ring": {"rx": 8160}, "ptp": {}}
    }
    plan = addressing.build(config.parse(raw))

    assert [t.pf for t in nic.targets(plan)] == [RADIO_PF]
    assert _target(plan).interfaces == (RADIO_PF,)


def test_the_release_lives_in_the_linuxptp_namespace() -> None:
    assert ptp.PTP_NAMESPACE == "linuxptp"


# --------------------------------------------------------------------------- #
# steps
# --------------------------------------------------------------------------- #


def test_ptp_runs_after_the_nic_prep_and_before_the_gnb() -> None:
    raw = reference_config()
    raw["xapps"] = []
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {
        RADIO_PF: {"vfs": [{"index": 1, "vlan": 0}], "ptp": {}}
    }
    plan = addressing.build(config.parse(raw))

    names = [s.name for s in build_deploy(plan, Path("/tmp")).steps]
    assert names.index("nic-ka6g-dev-wk05-enp23s0f1np1") < names.index(
        "ptp-ka6g-dev-wk05"
    )
    assert names.index("ptp-ka6g-dev-wk05") < names.index("gnb-gnb1")


def test_the_step_installs_the_vendored_chart_with_both_layers() -> None:
    raw = reference_config()
    raw["xapps"] = []
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {RADIO_PF: {"ptp": {}}}
    plan = addressing.build(config.parse(raw))

    step = next(
        s
        for s in build_deploy(plan, Path("/out")).steps
        if s.name == "ptp-ka6g-dev-wk05"
    )
    helm = next(c for c in step.commands if c.argv[0] == "helm")

    argv = list(helm.argv)
    assert argv[:4] == ["helm", "upgrade", "--install", "ptp-ka6g-dev-wk05"]
    assert "./ocudu_helm/charts/linuxptp" in argv
    assert argv[argv.index("-n") + 1] == "linuxptp"
    # Site layer first, generated per-node layer second (last one wins).
    files = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
    assert files[0] == "../linuxptp/values.yaml"
    assert files[1].endswith("ptp/ka6g-dev-wk05/values.yaml")


def test_teardown_uninstalls_ptp_after_the_gnb() -> None:
    raw = reference_config()
    raw["xapps"] = []
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {RADIO_PF: {"ptp": {}}}
    plan = addressing.build(config.parse(raw))

    destroyed = [s.name for s in build_destroy(plan).steps]
    assert destroyed.index("gnb-gnb1") < destroyed.index("ptp-ka6g-dev-wk05")


def _ptp_step(block: dict):
    raw = reference_config()
    raw["xapps"] = []
    raw["nodes"]["ka6g-dev-wk05"]["nics"] = {RADIO_PF: {"ptp": block}}
    plan = addressing.build(config.parse(raw))
    return next(
        s
        for s in build_deploy(plan, Path("/out")).steps
        if s.name == "ptp-ka6g-dev-wk05"
    )


def test_a_receiver_is_gated_on_the_offset_only() -> None:
    step = _ptp_step({})

    assert [c.argv[1:4] for c in step.commands] == [
        ("upgrade", "--install", "ptp-ka6g-dev-wk05"),
        ("-n", "linuxptp", "rollout"),
    ]
    assert "portState" not in " ".join(a for c in step.commands for a in c.argv)


def test_a_transmitter_is_gated_on_the_port_state() -> None:
    """A transmitter has no offset, so the gate must ask the daemon itself."""
    step = _ptp_step({"role": "transmitter", "ntp_assist": True})

    assert len(step.commands) == 3
    query = step.commands[-1].argv
    assert query[:2] == ("kubectl", "-n")
    assert "exec" in query
    # The pod runs two containers, so the ptp4l one has to be named.
    assert query[query.index("-c") + 1] == "linuxptp-ptp4l"
    assert f"daemonset/ptp-ka6g-dev-wk05" in query
    # `sh -c <script> sh <domain> <iface>...`: the domain is the last `-c`.
    script = query[query.index("-c", query.index("--")) + 1]
    assert "portState[[:space:]]+MASTER" in script
    # pmc defaults to domain 0 and ptp4l then answers nothing at all, which
    # looks exactly like a broken clock -- so the domain is passed through.
    assert query[-2] == "24"
    assert query[-1] == RADIO_PF
    assert "transmitter" in step.title
