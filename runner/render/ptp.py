"""PTP synchronisation for the radio, deployed as a DaemonSet per gNB node.

An OCUDU cell on an Open Fronthaul radio needs the host's PHC aligned with the
network's grandmaster *before* the radio starts: an unlocked clock produces a
cell that comes up and carries nothing, which is indistinguishable from a
fronthaul problem.  Today that is a hand-run `helm install ptp4l` in namespace
``linuxptp``; this module turns it into a step that runs with the gNB, from
``nodes[].ptp`` in the testbed file.

Why one release per node and not one shared DaemonSet: the chart takes a single
``interfaceNameList``, and two gNB machines usually synchronise over different
NICs.  A per-node release also gives each node its own DaemonSet name, so
``kubectl rollout status`` (and therefore the deploy step) fails on the node that
did not lock, instead of on "the ptp pod somewhere".

The chart itself is vendored with the gNB chart
(``ocudu_helm/charts/linuxptp``), so this module only renders the layer the
site owns: placement, interface and the protocol knobs that differ per testbed.
Everything else stays in the chart's own values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator

from ..addressing import AddressPlan
from ..config import NodeFacts, PtpRole, PtpSettings

#: Where the synchroniser lives.  One namespace for the whole cluster: it is
#: host-level plumbing, not part of a scenario, and the chart's default.
PTP_NAMESPACE = "linuxptp"

#: Release name and object name per node.  Same shape as ``nic-prep-<node>`` so
#: the two host-side steps read alike in a plan.
NAME_PREFIX = "ptp-"


def name_for(node: str) -> str:
    """Release name, DaemonSet name and step name for one node."""
    return f"{NAME_PREFIX}{node}"


def interfaces_for(facts: NodeFacts) -> tuple[str, ...]:
    """The node's PTP interfaces: the NIC keys whose block declares ``ptp``.

    Order is the order of the ``nics`` mapping, which matters: the chart gives
    ``phc2sys`` the FIRST interface, so the first block listed is the PHC that
    gets disciplined.
    """
    return tuple(pf for pf, nic in facts.nics.items() if nic.ptp)


@dataclass(frozen=True)
class PtpTarget:
    """One node that needs synchronising."""

    node: str
    settings: PtpSettings
    interfaces: tuple[str, ...]

    @property
    def name(self) -> str:
        return name_for(self.node)

    @property
    def interface_list(self) -> str:
        """The chart's spelling: interfaces separated by ``;``."""
        return ";".join(self.interfaces)

    @property
    def artifact(self) -> str:
        return f"ptp/{self.node}/values.yaml"


def targets(plan: AddressPlan) -> Iterator[PtpTarget]:
    """One target per node with at least one PTP interface, in config order.

    Settings come from the first PTP interface: validation refuses a node whose
    interfaces disagree on domain/transport/profile, because one release renders
    one ``linuxptp.cfg``.
    """
    for node_name, facts in plan.testbed.nodes.items():
        interfaces = interfaces_for(facts)
        if not interfaces:
            continue
        first = facts.nics[interfaces[0]].ptp
        assert first is not None  # interfaces only contains PTP blocks
        yield PtpTarget(node=node_name, settings=first, interfaces=interfaces)


def values(target: PtpTarget) -> dict[str, Any]:
    """The per-node values layer, on top of the chart's own defaults.

    Only what is per-node or per-site is here.  Deployment-wide knobs (probes,
    resources, image, ts2phc) are left to the chart so this file does not become
    a second, silently diverging copy of it.

    The protocol knobs sit DIRECTLY under ``config`` (``config.domainNumber``):
    that is the key path ``templates/configmap.yml`` reads.  An extra ``config``
    level renders, deploys and is silently ignored -- which is how a config that
    said ``domain: 24`` kept working only because 24 is also the chart default.
    """
    settings = target.settings
    transmits = settings.role is PtpRole.TRANSMITTER

    config: dict[str, Any] = {
        "dataset_comparison": settings.profile,
        "network_transport": settings.transport,
        # Strings: the chart writes them verbatim, and an int would render the
        # same, but keeping the type uniform avoids a mixed-type values file.
        "domainNumber": str(settings.domain),
        # Stated for both roles rather than left to the chart default: a node
        # that used to transmit and now receives (or the reverse) must not
        # depend on a value that lives somewhere else.  These are linuxptp's own
        # spellings of the two roles (it has no master/slave keys any more).
        "serverOnly": "1" if transmits else "0",
        "clientOnly": "0",
    }
    if transmits:
        assert settings.clock_class is not None  # normalised at parse time
        config["clockClass"] = str(settings.clock_class)

    layer: dict[str, Any] = {
        # Unique per node: two releases in one namespace must not fight over the
        # same DaemonSet name.
        "nameOverride": target.name,
        "fullnameOverride": target.name,
        "nodeSelector": {"kubernetes.io/hostname": target.node},
        "interfaceNameList": target.interface_list,
        "ntp": {"enabled": settings.ntp_assist},
        "config": config,
    }

    if transmits:
        # All three probes watch /tmp/ptp4l-healthy or /tmp/phc2sys-healthy, which
        # are only written while a receiver converges (phc2sys prints
        # `CLOCK_REALTIME rms ...`, ptp4l writes offsetFromMaster).  A transmitter
        # has neither, so with probes on: ptp4l is skipped by the chart itself
        # (it already knows about serverOnly) but the phc2sys container restarts
        # in a loop until the startup probe's 5-minute budget runs out, and the
        # pod never becomes Ready.  The runner's own check (port state MASTER on
        # the wire) replaces them.
        layer["livenessProbe"] = {"enabled": False}
        layer["startupProbe"] = {"enabled": False}
        layer["readinessProbe"] = {"enabled": False}
    else:
        layer["ptp4l"] = {"offsetLimitNs": settings.offset_limit_ns}

    return layer
