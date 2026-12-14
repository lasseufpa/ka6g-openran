"""O1 registration: which functions get authorised, and what SDNC is sent.

The O1 path fails *quietly*: SDNC drops a call-home connection whose key is not
in the allow-list, the NETCONF session never comes up, and the only symptom is an
empty topology in ODLUX.  So these tests pin the things that decide whether a
function can authenticate at all -- which functions are considered managed
elements, what identity each one is registered under, and that pruning the
allow-list never touches entries that are not ours.
"""

from __future__ import annotations

import base64
from dataclasses import replace

import pytest

from runner import addressing, config, o1
from tests.conftest import reference_config
from tests.test_split_gnb import split_config

PASSWORD = "s3cret"


# --------------------------------------------------------------------------- #
# which functions are managed elements
# --------------------------------------------------------------------------- #


def test_a_monolithic_ocudu_gnb_is_one_device() -> None:
    plan = addressing.build(config.parse(reference_config()))
    found = o1.devices(plan)

    assert [(d.node_id, d.role, d.deploy) for d in found] == [
        ("gnb1", "monolithic", "ocudu-gnb")
    ]
    device = found[0]
    assert device.gnb == "gnb1"
    assert device.namespace == "ran"
    assert device.secret == "ocudu-gnb-netconf-hostkey"
    # The mount point is what ODL names the node in topology-netconf, so it has
    # to match the id the device is registered under.
    assert device.mount_point == "ocudu-gnb1"


def test_a_split_gnb_is_three_devices_one_per_function() -> None:
    plan = addressing.build(config.parse(split_config()))
    found = o1.devices(plan)

    assert [(d.node_id, d.role) for d in found] == [
        ("gnb1-cu-cp", "cu_cp"),
        ("gnb1-cu-up", "cu_up"),
        ("gnb1-du", "du"),
    ]
    # Separate NETCONF servers, so separate keys: one shared host key is exactly
    # the bug that made ODL mount only the first function.
    assert len({d.secret for d in found}) == 3
    assert len({d.mount_point for d in found}) == 3
    assert {d.namespace for d in found} == {"ran"}


def test_two_gnbs_are_registered_independently() -> None:
    from tests.conftest import two_radio_config

    plan = addressing.build(config.parse(two_radio_config()))
    found = o1.devices(plan)

    assert [d.mount_point for d in found] == ["ocudu-gnb1", "ocudu-gnb2"]
    assert {d.namespace for d in found} == {"ran", "ran-2"}


def test_a_simulated_gnb_has_no_o1_device() -> None:
    """"A UERANSIM radio has no NETCONF server: nothing to authorise."""
    import copy

    raw = reference_config()
    raw["gnbs"] = [
        {
            "id": "sim1",
            "namespace": "sim",
            "node": "worker-1",
            "core": "core1",
            "kind": "ueransim",
            "count": 2,
            "attach": {"n2": "s3", "n3": "s7"},
            "radio": {"plmn": "00101", "tac": 1, "slices": [1]},
            "ues": {"count": 2},
        }
    ]
    plan = addressing.build(config.parse(copy.deepcopy(raw)))

    assert o1.devices(plan) == ()


def test_a_split_device_carries_its_deploy_name() -> None:
    """The key Secret and the Deployments must agree on the per-function name."""
    plan = addressing.build(config.parse(split_config()))
    found = o1.devices(plan)

    for device in found:
        assert device.deploy == device.node_id
        assert device.secret == f"{device.deploy}-netconf-hostkey"


# --------------------------------------------------------------------------- #
# what SDNC is told
# --------------------------------------------------------------------------- #


def test_device_payload_authorises_exactly_one_key() -> None:
    plan = addressing.build(config.parse(reference_config()))
    device = o1.devices(plan)[0]

    payload = o1.device_payload(device, "AAAAB3NzaC1yc2EAAAA", PASSWORD)
    (entry,) = payload["odl-netconf-callhome-server:device"]

    assert entry["unique-id"] == "ocudu-gnb1"
    assert entry["ssh-client-params"]["host-key"] == "AAAAB3NzaC1yc2EAAAA"
    assert entry["ssh-client-params"]["credentials"] == {
        "username": o1.NETCONF_USER,
        "passwords": [PASSWORD],
    }


def test_the_registered_key_is_the_bare_base64_body() -> None:
    """ODL base64-decodes this string and reads the algorithm from the blob.

    ``CallHomeAuthProviderImpl`` indexes an allowed device by
    ``AuthorizedKeysDecoder.decodePublicKey(host-key)``.  An ``ssh-rsa`` prefix
    is *not* part of that format -- SDNC's operational datastore reports the
    keys devices present in exactly this base64-only form.
    """
    line = "ssh-rsa AAAAB3NzaC1yc2EAAAA ocudu-gnb1-du\n"

    assert o1._key_body(base64.b64encode(line.encode()).decode()) == (
        "AAAAB3NzaC1yc2EAAAA"
    )


def test_an_absent_public_key_is_not_an_error() -> None:
    """A gNB deployed before O1 was enabled has no key yet: report, do not raise."""
    assert o1._key_body("") == ""


# --------------------------------------------------------------------------- #
# pruning the allow-list
# --------------------------------------------------------------------------- #


def test_stale_entries_are_pruned_to_the_planned_set() -> None:
    stale = o1.stale_node_ids(
        ("ocudu-gnb1", "ocudu-gnb1-du", "ocudu-old"),
        ("ocudu-gnb1", "ocudu-gnb1-du"),
    )

    assert stale == ("ocudu-old",)


def test_pruning_never_touches_another_users_entries() -> None:
    """Anything without our prefix belongs to someone else in the same SDNC."""
    stale = o1.stale_node_ids(
        ("some-other-vendor-gnb", "10.0.0.5_830", "ocudu-gnb1"),
        ("ocudu-gnb1",),
    )

    assert stale == ()


def test_a_renamed_gnb_releases_its_old_registration() -> None:
    """Renaming is the case where authorisations could otherwise accumulate."""
    stale = o1.stale_node_ids(("ocudu-gnb1-du",), ("ocudu-cell7-du",))

    assert stale == ("ocudu-gnb1-du",)


# --------------------------------------------------------------------------- #
# the deploy/destroy plan
# --------------------------------------------------------------------------- #


def _step_names(raw: dict) -> list[str]:
    from pathlib import Path

    from runner.render import xapps as xapps_render
    from runner.steps import build_deploy

    plan = addressing.build(config.parse(raw))
    # The descriptors are passed explicitly.  The default would read
    # `runner/generated/xapps/descriptors.json`, a gitignored artifact of
    # whichever scenario was rendered last, so this list would otherwise depend
    # on the developer's previous run (and fail with KeyError on any xApp the
    # stale file does not know).
    descriptors = xapps_render.render(plan)
    return build_deploy(plan, Path("/tmp"), descriptors=descriptors).step_names()


def test_o1_registration_runs_after_the_radio_and_before_nori() -> None:
    names = _step_names(reference_config())

    assert "o1" in names
    # The registration reads the auth Secret the radio step writes, so it cannot
    # run before it -- and the SMO must know the device before anything asserts.
    assert names.index("o1") > names.index("gnb-gnb1")
    assert names.index("o1") < names.index("xapps")


def test_an_o1_section_is_refused() -> None:
    """O1 is not a switch: the endpoint is derived, so the key was retired."""
    raw = reference_config()
    raw["o1"] = {"enabled": True}

    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)

    # The message has to say what to do, not just that the key is unknown.
    assert "no longer configurable" in str(excinfo.value)
    assert "o1 status" in str(excinfo.value)


def test_the_smo_endpoint_is_derived_not_typed() -> None:
    """`infra` installs the SMO, so its coordinates are constants."""
    assert o1.SMO_NAMESPACE == "onap"
    assert o1.SDNC_SERVICE == "sdnc"
    assert o1.SDNC_CREDENTIALS_SECRET == "onap-sdnc-odl-creds"
    assert o1.SDNC_PORT_FALLBACK == 8282
    # The listener the gNB dials is NOT the RESTCONF port.
    assert o1.CALL_HOME == "sdnc-callhome.onap.svc.cluster.local:4334"
    assert o1.CALLHOME_PORT != o1.SDNC_PORT_FALLBACK


def test_destroy_deregisters_before_tearing_the_radio_down() -> None:
    from runner.steps import build_destroy, outdir_default

    plan = addressing.build(config.parse(reference_config()))

    steps = build_destroy(plan, outdir_default())
    names = steps.step_names()

    # Once the gNB is uninstalled nothing is left to identify its entries by, so
    # the deregistration has to happen first.
    assert names.index("o1") < names.index("gnb-gnb1")
    argv = steps.steps[names.index("o1")].commands[0].argv
    assert argv[-2:] == ("o1", "deregister")
    # Losing the SMO mid-deregister must not abort the teardown.
    assert steps.steps[names.index("o1")].commands[0].ignore_failure is True


# --------------------------------------------------------------------------- #
# the host-key contract
# --------------------------------------------------------------------------- #


def test_one_host_key_is_shipped_and_it_is_the_registered_one() -> None:
    """The server installs the *first* key it finds, so shipping several is a trap.

    Whichever of ed25519/ecdsa/rsa sorts first is the identity every client sees,
    so the shipped key and the SMO registration must be the same one.
    """
    public = {name for name in o1.HOST_KEY_FILES if name.endswith(".pub")}

    assert public == {f"{o1.REGISTERED_KEY_KIND}.pub"}


def test_the_registered_key_is_one_odl_can_decode() -> None:
    # ODL 5.0.7 decodes only ssh-rsa, ssh-dss and ecdsa-sha2-nistp256: an ed25519
    # host key fails with "Unknown public key encoding: EdDSA", and ssh-rsa is
    # offered only as rsa-sha2, which older adapters cannot verify.
    assert o1.REGISTERED_KEY_KIND == "ssh_host_ecdsa_key"


def test_a_device_is_immutable() -> None:
    """Devices are keys in the allow-list diff; they must not be mutated in place."""
    plan = addressing.build(config.parse(reference_config()))
    device = o1.devices(plan)[0]

    with pytest.raises(Exception):
        device.node_id = "other"  # type: ignore[misc]
    assert replace(device, role="cu_cp").role == "cu_cp"
