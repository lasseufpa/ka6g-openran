"""UERANSIM values: the simulated gNB/UE fleet, generated from the address plan.

One Helm release per **(namespace, core)** pair, because the chart takes the AMF
address, the node and the macvlan parent NIC once per release -- everything it
deploys has to agree on them.  A gNB entry with ``kind: ueransim`` and
``count: N`` becomes N entries here, each with its own N2/N3 addresses, its own
switch attachment and its own IMSI block.

What this module does *not* do: invent addresses.  Every value comes from
``runner.addressing`` (which also derives the IMSIs), so the simulated gNBs and
the real ones cannot drift apart, and a direct-plane gNB gets a NAD with no
gateway exactly like an OCUDU gNB would.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..addressing import AddressPlan, PairPlan
from ..errors import RenderError
from .core import DNN_DATA
from .credentials import SIM_UE_KEY, SIM_UE_OPC

#: Chart defaults this renderer pins, so the image follows ``cluster.registry``
#: like every other component instead of the chart's own hardcoded registry.
UERANSIM_IMAGE = "ueransim-local"
UERANSIM_TAG = "traffic-v1"

#: A Helm release / object name.  The gNB ids and core ids decide these, so a
#: value that would not render a valid object is refused here rather than by the
#: API server halfway through the install.
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


@dataclass(frozen=True)
class Release:
    """One UERANSIM Helm release: a fleet of gNBs on one core in one namespace."""

    name: str
    namespace: str
    core_id: str
    node: str
    pairs: tuple[PairPlan, ...]

    @property
    def values_path(self) -> str:
        """Where this release's values live in the artefact tree.

        The NAMESPACE is part of the path, not decoration.  A Helm release name
        is only namespace-scoped, so two fleets for the same core -- one on the
        emulated transport, one attached directly, in `sim` and `sim-direct` --
        are both called `ueransim-core1`.  Keyed by release name alone they
        render to ONE file and the second overwrites the first, so `apply`
        would deploy the same values to both (the wrong switch, addresses and
        IMSI block for one of them, which then fails to attach).
        """
        return f"ueransim/{self.namespace}/{self.name}/values.yaml"


def release_name(core_id: str, namespace: str) -> str:
    """Helm release holding the simulated gNBs of ``core_id`` in ``namespace``.

    Releases are namespace scoped, so the core is enough to keep two fleets
    apart.  ``nameOverride`` is set to the same string (see :func:`render`), so
    two releases in one namespace cannot collide on ``ueransim-gnb-*`` objects.
    """
    return f"ueransim-{core_id}"


def releases(plan: AddressPlan) -> tuple[Release, ...]:
    """Group the simulated gNBs into the releases that will deploy them."""
    grouped: dict[tuple[str, str], list[PairPlan]] = {}
    for pair in plan.pairs:
        if not pair.pair.gnb.simulated:
            continue
        key = (pair.pair.gnb.namespace, pair.pair.core.id)
        grouped.setdefault(key, []).append(pair)

    out: list[Release] = []
    for (namespace, core_id), pairs in grouped.items():
        name = release_name(core_id, namespace)
        for value, what in ((name, "release"), (pairs[0].pair.gnb.id, "gNB id")):
            if not _DNS_LABEL.match(value):
                raise RenderError(
                    f"{what} {value!r} is not a DNS label, so the simulated "
                    f"release would be rejected by the API server; use lower "
                    f"case letters, digits and dashes"
                )
        out.append(
            Release(
                name=name,
                namespace=namespace,
                core_id=core_id,
                node=pairs[0].pair.gnb.node,
                pairs=tuple(pairs),
            )
        )
    return tuple(out)


def render(plan: AddressPlan, release: Release) -> dict[str, Any]:
    """Values for one UERANSIM release."""
    testbed = plan.testbed
    first = release.pairs[0].pair.gnb
    radio = first.radio
    core_plan = next(
        core for core in plan.cores if core.core.id == release.core_id
    )

    traffic: dict[str, Any] = {"enabled": False}
    if first.traffic is not None:
        traffic.update(first.traffic)

    gnbs: list[dict[str, Any]] = []
    for pair in release.pairs:
        gnb = pair.pair.gnb
        entry: dict[str, Any] = {
            "name": gnb.id,
            # Which fabric switch this gNB's traffic is injected on.  N3 is the
            # path the label describes (it is what the transport chart's own
            # topology documents), falling back to N2 when only that is emulated.
            "switch": pair.n3_switch or pair.n2_switch or "direct",
            "n2": _plane(
                pair.gnb_access_n2_ip if pair.uses_transport_n2 else pair.gnb_direct_n2_ip,
                pair.gnb_access_n2_gw if pair.uses_transport_n2 else None,
                pair.n2_block if pair.uses_transport_n2 else None,
            ),
            "n3": _plane(
                pair.gnb_access_n3_ip if pair.uses_transport_n3 else pair.gnb_direct_n3_ip,
                pair.gnb_access_n3_gw if pair.uses_transport_n3 else None,
                pair.n3_block if pair.uses_transport_n3 else None,
            ),
        }
        if pair.ue_count:
            entry["ues"] = {
                "startImsi": pair.ue_start_imsi,
                "count": pair.ue_count,
                "podSize": pair.ue_pod_size,
            }
        gnbs.append(entry)

    return {
        # Objects are `<nameOverride>-gnb-<gNB id>`; defaulting it to the release
        # name keeps two releases in one namespace from overwriting each other.
        "nameOverride": release.name,
        "image": {
            "repository": f"{testbed.cluster.registry}/{UERANSIM_IMAGE}",
            "tag": UERANSIM_TAG,
            "pullPolicy": "IfNotPresent",
        },
        "network": {
            "amfIp": _addr_only(core_plan.amf_n2_ip),
            "mcc": radio.plmn.mcc,
            "mnc": radio.plmn.mnc,
            "tac": radio.tac,
            "dnn": DNN_DATA,
            # Every simulated gNB of a release runs on the same node, which is
            # what lets the chart keep one `network.master`.
            "master": testbed.cni_iface(release.node),
        },
        "ue": {"auth": {"key": SIM_UE_KEY, "opc": SIM_UE_OPC}},
        "traffic": traffic,
        "nodeSelector": {"kubernetes.io/hostname": release.node},
        "gnbs": gnbs,
    }


def _plane(ip: str, gateway: str | None, destination: str | None) -> dict[str, Any]:
    """One N2/N3 block of the chart.

    ``gateway`` + ``destination`` are what steer the traffic into the fabric;
    omitting both is the chart's spelling of "this interface stays on the
    attached L2 segment", i.e. the direct-to-core case.
    """
    if gateway is None or destination is None:
        return {"ip": ip}
    return {"ip": ip, "gateway": gateway, "destination": destination}


def _addr_only(cidr: str) -> str:
    return cidr.split("/", 1)[0]
