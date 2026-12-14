"""Host NIC preparation: config -> converge script -> DaemonSet -> steps.

What this covers is the part that used to be two systemd units typed by hand on
every gNB machine: the PF ring buffers and the per-VF MAC/VLAN that the SR-IOV
operator cannot express. The tests pin the properties that make the podified
version safe — it waits for the VFs, it compares before writing, it reports
readiness from evidence, and it renders exactly the values from the file.

The block is keyed by PF, because a machine can carry two radios on two NICs:
each (node, PF) pair gets its own DaemonSet and its own script, so one radio's
ring sizes or VLAN can never be written onto another radio's NIC.
"""

from __future__ import annotations

import yaml
import pytest

from runner import addressing, config
from runner.render import nic
from runner.steps import build_deploy, build_destroy
from tests.conftest import (
    SRIOV_RESOURCE,
    RADIO_PF,
    ocudu_config,
    radio_hw,
    reference_config,
    vf,
)

NIC = {
    "ring": {"rx": 8160, "tx": 8160},
    "vfs": [vf(0, vlan=564), vf(1, vlan=0)],
}


def _plan(**overrides):
    raw = reference_config()
    raw["nodes"]["worker-6"]["nics"] = {RADIO_PF: {**NIC, **overrides}}
    return addressing.build(config.parse(raw))


def _node(plan):
    return plan.testbed.nodes["worker-6"]


def _target(plan, pf: str = RADIO_PF):
    return next(t for t in nic.targets(plan) if t.pf == pf)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #


def test_nic_is_optional() -> None:
    plan = addressing.build(config.parse(reference_config()))
    assert plan.testbed.nodes["worker-6"].nics == {}


def test_nic_block_is_parsed() -> None:
    nic_cfg = _node(_plan()).nics[RADIO_PF]
    assert (nic_cfg.ring_rx, nic_cfg.ring_tx) == (8160, 8160)
    assert [v.index for v in nic_cfg.vfs] == [0, 1]
    assert nic_cfg.vfs[0].vlan == 564
    assert nic_cfg.vfs[1].vlan == 0
    # MACs are normalised, so the script and the comparison agree on case.
    assert nic_cfg.vfs[0].mac == "02:00:00:42:ac:11"


def test_only_the_keys_present_are_set() -> None:
    """`None` means "leave it to the operator", not "unset it"."""
    raw = _plan(vfs=[{"index": 0, "mac": "02:00:00:42:ac:11"}])
    v = raw.testbed.nodes["worker-6"].nics[RADIO_PF].vfs[0]
    assert (v.vlan, v.spoofchk, v.trust, v.mtu) == (None, None, None, None)


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        ({"ring": {"rx": 0}}, "out of range"),
        ({"ring": {"rx": 99999}}, "out of range"),
        ({"vfs": [{"index": 0, "mac": "nope"}]}, "not a MAC address"),
        ({"vfs": [{"index": 0, "vlan": 5000}]}, "out of range (0..4094"),
        ({"vfs": [{"index": 0, "mtu": 100}]}, "out of range (576..9216)"),
        ({"vfs": [{"index": 0}, {"index": 0}]}, "declared twice"),
        ({"vfs": [{"index": -1}]}, "must be >= 0"),
        ({"vfs": [{"index": 0, "speed": 25}]}, "unknown key"),
        ({"ring": {"depth": 8}}, "unknown key"),
        # `pf` is the map key now; keeping it inside the block would silently
        # do nothing, so it is an error.
        ({"pf": RADIO_PF}, "unknown key"),
    ],
)
def test_invalid_nic_block_is_rejected(block, expected) -> None:
    raw = reference_config()
    raw["nodes"]["worker-6"]["nics"] = {RADIO_PF: {**NIC, **block}}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert expected in str(excinfo.value)


def test_an_empty_pf_key_is_rejected() -> None:
    raw = reference_config()
    raw["nodes"]["worker-6"]["nics"] = {"": NIC}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    # The PF name is the key, so an empty one has no honest meaning.
    assert "nics[]" in str(excinfo.value)


def test_nic_on_a_node_without_a_gnb_only_warns() -> None:
    raw = reference_config()
    raw["nodes"]["worker-1"]["nics"] = {"ens18": {"ring": {"rx": 1024}}}
    warnings = config.parse(raw).warnings
    assert any("nics: declared but no gNB runs on worker-1" in w for w in warnings)


def test_a_radio_naming_an_undeclared_nic_warns() -> None:
    """A typo in `radio.pf` would otherwise silently skip host preparation."""
    raw = reference_config()
    raw["nodes"]["worker-6"]["nics"] = {RADIO_PF: NIC}
    raw["gnbs"][0]["radio"]["pf"] = "enp99s0f9np9"
    warnings = config.parse(raw).warnings
    assert any("enp99s0f9np9" in w and "will not be prepared" in w for w in warnings)


def test_the_old_node_level_spelling_still_works_for_one_node() -> None:
    """Files written before `radio.pf` keep working, with a warning."""
    raw = reference_config()
    radio = raw["gnbs"][0]["radio"]
    for key in ("pf", "vf_pci", "sriov_resource", "ru_mac"):
        radio.pop(key)
    raw["nodes"]["worker-6"].update(
        dpdk_pci="0000:01:00.1",
        sriov_resource=SRIOV_RESOURCE,
        ru_mac="02:00:00:00:00:01",
        nics={RADIO_PF: NIC},
    )
    cfg = config.parse(raw)
    assert cfg.gnbs[0].radio.vf_pci == "0000:01:00.1"
    assert cfg.gnbs[0].radio.sriov_resource == SRIOV_RESOURCE
    assert cfg.gnbs[0].radio.ru_mac == "02:00:00:00:00:01"
    # One declared NIC, so there is nothing to guess about which one it is.
    assert cfg.gnbs[0].radio.pf == RADIO_PF
    assert any("old spelling" in w for w in cfg.warnings)


def test_stating_the_vf_in_both_places_is_refused() -> None:
    """Two sources for one value is how the UPF placement went wrong."""
    raw = reference_config()
    raw["nodes"]["worker-6"].update(
        dpdk_pci="0000:01:00.9", nics={RADIO_PF: NIC}
    )
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "state it in one place" in str(excinfo.value)


def test_a_radio_can_state_its_cell_centre() -> None:
    """`dl_arfcn` is the cell centre; `band` is the band it belongs to."""
    raw = reference_config()
    raw["gnbs"][0]["radio"].update(dl_arfcn=632192, band=78)
    radio = config.parse(raw).gnbs[0].radio
    assert radio.dl_arfcn == 632192
    assert radio.band == 78


def test_an_arfcn_outside_the_nr_range_is_refused() -> None:
    raw = reference_config()
    raw["gnbs"][0]["radio"]["dl_arfcn"] = 4_000_000
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "outside the NR-ARFCN range" in str(excinfo.value)


def test_a_band_outside_the_nr_bands_is_refused() -> None:
    raw = reference_config()
    raw["gnbs"][0]["radio"]["band"] = 0
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "not an NR band number" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# the converge script
# --------------------------------------------------------------------------- #


def test_script_contains_exactly_the_configured_commands() -> None:
    plan = _plan()
    text = nic.script(plan, _target(plan))

    assert "ethtool -G \"$PF\" rx 8160 tx 8160" in text
    assert f"PF='{RADIO_PF}'" in text
    assert (
        f'ip link set dev "{RADIO_PF}" vf 0 mac 02:00:00:42:ac:11 vlan 564 '
        "spoofchk off mtu 9216" in text
    )
    assert f'ip link set dev "{RADIO_PF}" vf 0 trust on' in text
    # VF 1 is untagged: OCUDU puts the VLAN on in software, and a hardware tag
    # on top of it is QinQ, which the radio drops.
    assert f'ip link set dev "{RADIO_PF}" vf 1 mac 02:00:00:42:ac:11 vlan 0' in text
    assert "check_vf 0 '02:00:00:42:ac:11' '564' 'off' 'on'" in text
    assert "check_vf 1 '02:00:00:42:ac:11' '0' 'off' 'on'" in text


def test_script_waits_before_writing_and_reports_evidence() -> None:
    plan = _plan()
    text = nic.script(plan, _target(plan))

    # The VFs do not exist when the pod starts; waiting is not optional.
    assert "waiting for vf" in text
    assert "is the SR-IOV policy applied?" in text
    # Compare first: a restart on a correct node must not touch a live VF.
    assert "NIC already in the requested state" in text
    # Drift is re-applied, because the operator and driver reloads reset this.
    assert "drift detected, re-applying" in text
    # Readiness is the marker, not the process starting -- and the marker is
    # written only when the state is verifiably correct.
    assert 'if ensure; then\n    touch "$MARKER"' in text
    assert "not marking ready" in text


def test_ring_only_block_emits_no_vf_commands() -> None:
    plan = _plan(vfs=[])
    text = nic.script(plan, _target(plan))
    assert "ethtool -G" in text
    assert "ip link set" not in text
    assert "check_vf" in text  # the helper exists, it is simply never called


def test_the_script_key_and_the_command_agree() -> None:
    """A mismatch here is a CrashLoopBackOff, not a config error."""
    from runner.render import render_all

    docs = render_all(_plan())[f"nic/worker-6/{RADIO_PF}/manifest.yaml"]
    configmap, daemonset = docs
    key = next(iter(configmap["data"]))
    command = daemonset["spec"]["template"]["spec"]["containers"][0]["command"]
    assert command[-1] == f"/scripts/{key}"


# --------------------------------------------------------------------------- #
# manifests and steps
# --------------------------------------------------------------------------- #


def test_renders_a_configmap_and_a_daemonset_for_real() -> None:
    from runner.render import render_all

    docs = render_all(_plan())[f"nic/worker-6/{RADIO_PF}/manifest.yaml"]
    assert [doc["kind"] for doc in docs] == ["ConfigMap", "DaemonSet"]
    # `write()` turns that list into a multi-document file.
    assert list(yaml.safe_load_all(yaml.safe_dump_all(docs))) == docs


def test_daemonset_carries_the_privileges_it_needs_and_no_more() -> None:
    from runner.render import render_all

    docs = render_all(_plan())[f"nic/worker-6/{RADIO_PF}/manifest.yaml"]
    ds = docs[1]
    pod = ds["spec"]["template"]["spec"]

    # Same namespace as the radio it prepares, and pinned to its node.
    assert ds["metadata"]["namespace"] == "ran"
    assert pod["nodeSelector"] == {"kubernetes.io/hostname": "worker-6"}
    # hostNetwork to see the host's PF; privileged to write to it.  Nothing from
    # the host filesystem, which is what would make this the systemd route.
    assert pod["hostNetwork"] is True
    assert pod["containers"][0]["securityContext"] == {"privileged": True}
    assert "hostPID" not in pod
    assert "volumes" in pod and all(
        v.get("configMap") for v in pod["volumes"]
    ), "the only volume may be the generated script"


def test_nic_is_rendered_only_where_the_config_asks() -> None:
    from runner.render import render_all

    artifacts = render_all(addressing.build(config.parse(reference_config())))
    assert not [k for k in artifacts if k.startswith("nic/")]


def test_two_radios_on_one_node_get_their_own_preparation() -> None:
    """The whole point of `radio.pf`: a second gNB on the same machine."""
    from runner.render import render_all

    raw = reference_config()
    raw["nodes"]["worker-6"]["nics"] = {
        RADIO_PF: NIC,
        "ens1f1": {"ring": {"rx": 4096, "tx": 4096}, "vfs": [vf(2, vlan=0)]},
    }
    raw["gnbs"].append(
        {
            "id": "gnb2",
            "namespace": "ran-2",
            "node": "worker-6",
            "core": "core1",
            "attach": {"n2": "s1", "n3": "s2"},
            "ocudu": ocudu_config(),
            "radio": {
                "plmn": "00101",
                "tac": 1,
                "gnb_id": 412,
                "pci": 2,
                **radio_hw(
                    pf="ens1f1",
                    vf_pci="0000:01:00.3",
                    ru_mac="02:00:00:00:00:02",
                ),
            },
        }
    )
    plan = addressing.build(config.parse(raw))

    artifacts = [k for k in render_all(plan) if k.startswith("nic/")]
    assert artifacts == [
        f"nic/worker-6/{RADIO_PF}/manifest.yaml",
        "nic/worker-6/ens1f1/manifest.yaml",
    ]

    names = sorted(t.name for t in nic.targets(plan))
    assert names == [
        f"nic-prep-worker-6-{RADIO_PF}",
        "nic-prep-worker-6-ens1f1",
    ]

    # Each script writes to its own PF only.
    second = nic.script(plan, _target(plan, "ens1f1"))
    assert "PF='ens1f1'" in second
    assert "vf 2 " in second
    assert RADIO_PF not in second

    # And the second radio's prep lands in its own namespace.
    assert _target(plan, "ens1f1").namespace == "ran-2"


def test_nic_step_runs_before_the_gnb_and_is_removed_last() -> None:
    from pathlib import Path

    raw = reference_config()
    raw["xapps"] = []  # the xApp step reads rendered descriptors from disk
    raw["nodes"]["worker-6"]["nics"] = {RADIO_PF: NIC}
    plan = addressing.build(config.parse(raw))
    step = f"nic-worker-6-{RADIO_PF}"

    names = [s.name for s in build_deploy(plan, Path("/tmp")).steps]
    assert names.index(step) < names.index("gnb-gnb1")

    destroyed = [s.name for s in build_destroy(plan).steps]
    # Teardown is reverse order: the gNB goes first, the NIC prep that outlived
    # it last.  The NIC keeps its settings; nothing tries to undo them.
    assert destroyed.index("gnb-gnb1") < destroyed.index(step)
