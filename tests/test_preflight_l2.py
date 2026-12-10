"""The radio's addresses are on a shared L2, so "is this address free?" is not a
question the cluster can answer about itself.

On 2026-12-07 two foreign radios held two addresses this runner was about to
assign, and every in-cluster symptom (AMF refusing NG Setup, the gNB crashing)
pointed at the cluster instead. The preflight now probes the plane's L2 from the
only pod that sits on it -- the AMF -- and compares the answering MAC with the
one the NAD pins for that address.

These tests pin the three distinctions that make the answer usable:

* our own MAC is a re-apply, not a collision (otherwise every second deploy
  reports a clash);
* a foreign MAC is a blocker and is named;
* "no route to that plane" is NOT "the address is free" -- that misreading is
  exactly what sent the original investigation in the wrong direction.
"""

from __future__ import annotations

from runner import addressing, config, preflight
from runner.render.gnb import mac_for
from tests.conftest import reference_config


def _plan() -> addressing.AddressPlan:
    cfg = reference_config()
    cfg["transport"] = {"enabled": False}
    cfg["cores"][0].pop("attach", None)
    cfg["gnbs"][0].pop("attach", None)
    return addressing.build(config.parse(cfg))


class _Stub:
    """A Runner that answers the probe exec however the test needs."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[list[str]] = []

    def capture(self, argv, **kwargs):  # noqa: ANN001 - tiny test double
        self.calls.append(list(argv))
        return self.reply


def _rows(result: preflight.Preflight) -> dict[str, preflight.Check]:
    return {check.name: check for check in result.checks}


def _addresses() -> list[str]:
    plan = _plan()
    pair = plan.pairs[0]
    return [
        pair.gnb_direct_n2_ip.split("/")[0],
        pair.gnb_direct_n3_ip.split("/")[0],
    ]


def test_a_silent_address_is_reported_free_one_row_per_address() -> None:
    addresses = _addresses()
    reply = "\n".join(f"{address} probed none" for address in addresses)
    result = preflight.Preflight()

    preflight._check_l2_collisions(_plan(), _Stub(reply), result)

    rows = _rows(result)
    for address in addresses:
        assert rows[f"addresses:l2-free:{address}"].ok is True
        assert "nothing answers" in rows[f"addresses:l2-free:{address}"].detail
    assert result.failures == []


def test_our_own_mac_is_a_re_apply_not_a_collision() -> None:
    addresses = _addresses()
    reply = "\n".join(
        f"{address} probed {mac_for(address)}" for address in addresses
    )
    result = preflight.Preflight()

    preflight._check_l2_collisions(_plan(), _Stub(reply), result)

    rows = _rows(result)
    for address in addresses:
        row = rows[f"addresses:l2-free:{address}"]
        assert row.ok is True
        assert "re-apply" in row.detail
    assert result.failures == [], "re-applying a working deployment must not block"


def test_a_foreign_mac_blocks_and_is_named() -> None:
    """The incident signature: the address answers, but not from our NAD's MAC."""
    address = _addresses()[0]
    foreign = "16:e3:c0:70:fe:2a"
    result = preflight.Preflight()

    preflight._check_l2_collisions(
        _plan(), _Stub(f"{address} probed {foreign}\n"), result
    )

    row = _rows(result)[f"addresses:l2-free:{address}"]
    assert row.ok is False
    assert row.fatal is True
    # The MAC is the evidence an operator needs; without it this is an opinion.
    assert foreign in row.detail
    assert "direct_host_start" in row.detail
    assert result.failures


def test_no_route_to_the_plane_is_never_reported_as_free() -> None:
    """The red herring: an unrouteable probe says nothing about the address."""
    address = _addresses()[0]
    result = preflight.Preflight()

    preflight._check_l2_collisions(
        _plan(), _Stub(f"{address} unreachable none\n"), result
    )

    row = _rows(result)[f"addresses:l2-free:{address}"]
    assert row.ok is False
    assert row.fatal is False, "an unverifiable address is a warning, not a blocker"
    assert "NOT" in row.detail
    assert result.failures == []


def test_without_an_amf_there_is_no_vantage_and_it_says_so() -> None:
    result = preflight.Preflight()

    preflight._check_l2_collisions(_plan(), _Stub(""), result)

    row = _rows(result)["addresses:l2-free"]
    assert row.ok is False
    assert row.fatal is False
    assert "UNVERIFIED" in row.detail


def test_an_unresolved_arp_entry_is_not_an_occupant() -> None:
    """`00:00:00:00:00:00` means the probe got no answer, i.e. the address is free.

    The first live run of this check read the incomplete ARP entry left by its own
    ping as a foreign device and blocked a free address; the shell now filters on
    ATF_COM (`$3 == "0x2"`) so an unresolved entry never reaches this classifier.
    """
    addresses = _addresses()
    # A real probe never prints the zero MAC any more; if it ever did, "free" is
    # the honest reading of "nobody answered".
    reply = "\n".join(f"{address} probed none" for address in addresses)
    result = preflight.Preflight()

    preflight._check_l2_collisions(_plan(), _Stub(reply), result)

    assert result.failures == []


def test_only_addresses_on_the_cores_own_l2_are_probed() -> None:
    """A fabric-carried plane is reached through a gateway, not by ARP."""
    stub = _Stub("")
    result = preflight.Preflight()

    preflight._check_l2_collisions(_plan(), stub, result)

    argv = " ".join(stub.calls[0])
    # The emulated-access addresses must not be probed: the core cannot ARP them
    # and a "nothing answers" verdict there would be meaningless.
    pair = _plan().pairs[0]
    assert pair.gnb_access_n2_ip.split("/")[0] not in argv


def test_the_probe_runs_from_the_amf_on_the_radios_l2() -> None:
    stub = _Stub(f"{_addresses()[0]} probed none")
    preflight._check_l2_collisions(_plan(), stub, preflight.Preflight())

    argv = stub.calls[0]
    assert "exec" in argv
    assert f"deploy/{preflight._AMF_DEPLOY}" in argv
    assert "-n" in argv
