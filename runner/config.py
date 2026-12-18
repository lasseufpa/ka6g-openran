"""Load, validate and derive the testbed description.

``testbed.yaml`` carries only what is *site specific*:

* cluster endpoints (registry, the IP users reach NodePorts on),
* one entry per node with its hardware facts (NIC names, DPDK PCI address,
  SR-IOV resource, PTP interface),
* the optional singleton transport network,
* the list of cores and the list of gNBs, each gNB naming the core it serves.

It deliberately does **not** carry N2/N3 addresses, subnets, VLANs or ports.
Those come from :mod:`runner.addressing`, which derives them from the ordinal of
each gNB/core pair so that instance 1 always reproduces the reference
deployment and instance 2 gets a disjoint allocation automatically.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Mapping

import yaml

from . import fabric
from .errors import ConfigError
from .ocudu import (
    OCUDU_COMPONENTS,
    OcuduSource,
    image_tag_for,
    required_components,
)

#: What the ops WorkflowTemplate allows ONE run to take (activeDeadlineSeconds
#: in ops/argo/workflowtemplate-ops.yaml).  Kept here so the cadence check below
#: can compare the tick against it instead of hardcoding 540 in two places.
ARGO_RUN_CEILING_SECONDS = 540

#: How much of a tick a run may use.  A run that finishes 10 s before the next
#: tick is already too close: with concurrencyPolicy: Forbid, an overlong run
#: does not merely run late, it makes the NEXT tick be skipped.
ARGO_TICK_MARGIN_SECONDS = 60

#: The cadence used when `argo.schedule` is not given.  Same value as the
#: hand-written ops/argo/cronworkflow-reconcile.yaml, so an omitted key cannot
#: silently change the loop's rhythm.
DEFAULT_ARGO_SCHEDULE = "*/10 * * * *"

#: robfig/cron descriptors (Argo uses that parser) and their tick length.
_CRON_DESCRIPTOR = {
    "@hourly": 3600,
    "@daily": 86400,
    "@midnight": 86400,
    "@weekly": 7 * 86400,
    "@monthly": 30 * 86400,
    "@yearly": 365 * 86400,
    "@annually": 365 * 86400,
}

_CRON_EVERY = re.compile(r"^@every\s+(\d+[smh])+$")
_CRON_EVERY_PART = re.compile(r"(\d+)([smh])")
_CRON_FIELD = re.compile(r"^[0-9A-Za-z*/,\-]+$")
_CRON_STEP = re.compile(r"^\*/(\d+)$")

#: A unicast-looking MAC.  `ip link set ... vf N mac` rejects malformed input at
#: apply time, on the node, after the DaemonSet is already rolling -- so the
#: shape is checked here instead.
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

#: The one attachment value that is not a switch name: traffic for that plane
#: never enters the emulated fabric and the gNB sits on the core's own subnets.
ATTACH_DIRECT = "direct"


def cron_interval_seconds(schedule: str) -> int | None:
    """Best-effort length of one tick, in seconds.

    Only the shapes that can be read without a cron engine are handled --
    ``*/N`` in the minute field, an explicit minute, a fixed-hour expression,
    the ``@`` descriptors and ``@every <duration>``.  Anything else returns
    ``None``, which *suppresses* the cadence check below instead of guessing:
    a wrong warning about the loop's rhythm is worse than no warning.
    """
    schedule = schedule.strip()
    if schedule in _CRON_DESCRIPTOR:
        return _CRON_DESCRIPTOR[schedule]
    if schedule.startswith("@every"):
        parts = _CRON_EVERY_PART.findall(schedule)
        if not parts:
            return None
        unit = {"s": 1, "m": 60, "h": 3600}
        return sum(int(count) * unit[name] for count, name in parts)

    fields = schedule.split()
    if len(fields) != 5:
        return None
    minute, hour = fields[0], fields[1]
    if minute == "*":
        return 60
    step = _CRON_STEP.match(minute)
    if step:
        return int(step.group(1)) * 60
    if minute.isdigit():
        return 3600 if hour == "*" else None
    return None

# --------------------------------------------------------------------------- //
# Small typed values
# --------------------------------------------------------------------------- //

SUPPORTED_XAPPS = ("kpm", "ccc")

#: rApps this runner can package and hand to the Non-RT RIC rAppManager.  They
#: are listed separately from the xApps because they live on the other side of
#: the A1 interface: an xApp is installed by ``dms_cli`` into the near-RT RIC, an
#: rApp is a CSAR the rAppManager deploys as a Helm release.
SUPPORTED_RAPPS = ("slicing",)

#: Bucket the xApps write to when ``cluster.influx_bucket`` is not stated.
#: Must match the bucket the InfluxDB initScripts create (48h retention).
DEFAULT_INFLUX_BUCKET = "ran_metrics"

#: NodePort the local ChartMuseum answers on.  An rApp package names an absolute
#: artifact repository (the rAppManager pulls the chart from there), so the
#: address is rendered into the package from this port and
#: ``cluster.access_ip``.  Must match ``components.chartmuseum.node_port`` in the
#: ``infra`` config when that installer built the cluster.
DEFAULT_CHARTMUSEUM_PORT = 32085

#: Per-radio defaults.  They reproduce the reference deployment exactly.
DEFAULT_PLMN = "00101"
DEFAULT_TAC = 1
DEFAULT_SLICES: tuple[int, ...] = (1, 2, 3)

#: offsetFromMaster a receiver must stay within before readiness is withdrawn.
#: 25 ns is the G.8275.x budget for a radio that has to align its own air
#: interface.
DEFAULT_PTP_OFFSET_LIMIT_NS = 25

#: clockClass announced by a node acting as transmitter: 6 = primary reference.
#: 248 (the ptp4l default) is the standard's "slave-only" class, and a receiver
#: is entitled to ignore an announce that carries it, which is exactly the
#: failure mode of a home-made clock source.
DEFAULT_PTP_CLOCK_CLASS = 6


@dataclass(frozen=True)
class Plmn:
    """A 3GPP PLMN, kept in both spellings the charts ask for."""

    mcc: str
    mnc: str

    @property
    def digits(self) -> str:
        """The 5- or 6-digit form used by the gNB ("00101")."""
        return f"{self.mcc}{self.mnc}"


def parse_plmn(value: Any, where: str) -> Plmn:
    if not isinstance(value, (str, int)):
        raise ConfigError(f"{where}: expected a string like '00101', got {value!r}")
    text = str(value).strip()
    if not text.isdigit():
        raise ConfigError(f"{where}: PLMN must be digits only, got {text!r}")
    if len(text) == 5:
        return Plmn(mcc=text[:3], mnc=text[3:])
    if len(text) == 6:
        return Plmn(mcc=text[:3], mnc=text[3:])
    raise ConfigError(
        f"{where}: PLMN must have 5 or 6 digits (MCC 3 + MNC 2/3), got {text!r}"
    )


# --------------------------------------------------------------------------- //
# Model
# --------------------------------------------------------------------------- //


@dataclass(frozen=True)
class Cluster:
    registry: str
    access_ip: str
    argo_node: str | None = None
    #: Bucket the xApps write to.  Stated, not discovered: the InfluxDB install's
    #: ``adminUser.bucket`` is the admin account's default bucket (``default``),
    #: not the metrics bucket, and mirroring it silently sent every KPI there.
    influx_bucket: str = "ran_metrics"
    #: ChartMuseum NodePort, used only to render the artifact repository of an
    #: rApp package (see ``DEFAULT_CHARTMUSEUM_PORT``).
    chartmuseum_port: int = DEFAULT_CHARTMUSEUM_PORT

    @property
    def registry_host(self) -> str:
        return self.registry.rsplit(":", 1)[0]


@dataclass(frozen=True)
class Ocudu:
    """How one ``kind: ocudu`` gNB is built and which source revisions it uses.

    Each image is built from a git tag or commit in the vendored source
    submodule: ``sources.{gnb}`` for a monolithic gNB, or
    ``sources.{cu_cp,cu_up,du}`` for a split one, plus the two O1 sidecars
    (``o1_adapter`` and ``netconf``), which have their own upstream repos and
    therefore their own revisions.  The registry and image repositories are
    inherited from ``cluster.registry`` and the runner's fixed layout.

    ``march`` is the C++ compiler target (``x86-64-v3`` or ``x86-64-v4``, or
    ``auto`` where the runner reads the nodes' AVX-512 NFD label), not a source
    or image tag.  ``build`` is ``auto`` (build only when the image is absent),
    ``always`` or ``never``.

    ``config`` is the escape hatch for OCUDU's own parameters: a mapping in the
    gNB config file's own vocabulary (``cell_cfg.pdsch.max_rank``, ...) whose
    leaves overwrite the values the runner would otherwise render.  It is
    applied to the O1 datastore, which is what both shapes actually run on (see
    ``runner/render/cell_overrides.py``).
    """

    build: str = "auto"
    march: str = "auto"
    sources: Mapping[str, OcuduSource] = field(default_factory=dict)
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VfSettings:
    """Per-VF attributes the SR-IOV operator cannot express.

    Only the keys present in the file are applied: ``None`` means "leave it to
    the operator", which is why every field is optional rather than carrying a
    guessed default.
    """

    index: int
    mac: str | None = None
    vlan: int | None = None
    spoofchk: bool | None = None
    trust: bool | None = None
    mtu: int | None = None


class PtpRole(StrEnum):
    """Which end of the PTP relationship an interface is.

    ``receiver`` (the default) is the normal deployment: an external clock
    source, or a boundary clock on the fronthaul switch, drives this NIC's PHC.

    ``transmitter`` makes this interface the source of time for whatever is
    plugged into it -- the direct-cable lab case, where an O-RU on the other
    end of a DAC is the receiver and there is no switch to carry time.

    The words are IEEE 1588-2019's own (``timeTransmitter`` / ``timeReceiver``),
    and they map one-to-one onto linuxptp's ``serverOnly`` / ``clientOnly``
    keys, which is what the chart actually renders.
    """

    RECEIVER = "receiver"
    TRANSMITTER = "transmitter"


@dataclass(frozen=True)
class NicTuning:
    """Host-side preparation of ONE PF of a node.

    Neither part is expressible in a ``SriovNetworkNodePolicy``: ring buffer
    sizes are a PF-level ``ethtool`` setting, and a per-VF MAC (plus the VLAN a
    fronthaul needs) has no field in the operator's API.  Tuning is keyed by PF
    because that is the unit the settings apply to -- a node with two radios on
    two NICs has two of these, and one DaemonSet converges each.
    """

    ring_rx: int | None = None
    ring_tx: int | None = None
    vfs: tuple[VfSettings, ...] = ()
    #: Present when THIS interface is a PTP synchronisation port.
    ptp: PtpSettings | None = None


@dataclass(frozen=True)
class PtpSettings:
    """IEEE 1588 synchronisation, declared on the NIC it applies to.

    PTP is a property of an INTERFACE, not of the machine: each PTP-capable NIC
    has its own PHC, and the chart runs one ``ptp4l`` with one ``-i`` per
    interface.  So the block lives inside ``nics.<iface>`` and the interface it
    belongs to is the key -- there is no second place to name it.

    Two limits are inherited from the chart and stated rather than hidden: all
    interfaces of a node share one domain/profile (a single ``linuxptp.cfg``),
    and ``phc2sys`` disciplines only the PHC of the first one listed.
    """

    #: Which end of the relationship this interface is (see :class:`PtpRole`).
    role: PtpRole = PtpRole.RECEIVER
    #: PTP domain -- MUST match the other end of the link.
    domain: int = 24
    #: L2 (G.8275.1 style, the default here) or UDPv4.
    transport: str = "L2"
    #: dataset_comparison profile; G.8275.x is the telecom profile.
    profile: str = "G.8275.x"
    #: offsetFromMaster threshold in ns before readiness is withdrawn.  Receiver
    #: only: a transmitter has no upstream clock to be offset from.
    offset_limit_ns: int = DEFAULT_PTP_OFFSET_LIMIT_NS
    #: Seed the PHC from NTP before starting PTP (cold starts only).
    ntp_assist: bool = False
    #: clockClass announced when this interface transmits.  ``None`` for a
    #: receiver, whose class comes from the clock it follows.
    clock_class: int | None = None


@dataclass(frozen=True)
class NodeFacts:
    """Hardware/OS facts of one cluster node.

    Declared once per node; instances reference a node by name.

    Only what is genuinely per-NODE lives here.  The radio hardware moved to the
    gNB entry (``gnbs[].radio``): a node can host several radios, each on its own
    PF/VF, so "the VF this gNB binds" is not a property of the machine.

    ``dpdk_pci``/``sriov_resource``/``ru_mac`` are the pre-``radio.pf`` spelling
    and are still read for a node that hosts exactly one gNB, with a warning.
    """

    name: str
    cni_iface: str
    dpdk_pci: str | None = None
    sriov_resource: str | None = None
    ru_mac: str | None = None
    #: Host-side NIC preparation, keyed by PF interface name.  A block may
    #: declare NIC tuning, a PTP role, or both.
    nics: Mapping[str, NicTuning] = field(default_factory=dict)


@dataclass(frozen=True)
class Transport:
    """The transport network.  Singleton: one ONOS + one Mininet pod.

    ``topology`` is **required** when the transport is enabled: the runner does
    not generate a fabric of its own.  It names a topology document (see
    :mod:`runner.fabric` for where it is looked up), whose switches are the
    attachment points and whose addresses the generated access subnets must
    avoid.
    """

    enabled: bool
    namespace: str = "tp-net"
    node: str | None = None
    topology: str | None = None

    @property
    def switches(self) -> tuple[str, ...]:
        """Switch names an ``attach`` value may use (none when disabled)."""
        if not self.enabled or self.topology is None:
            return ()
        return fabric.usable_switches(self.topology)


@dataclass(frozen=True)
class Core:
    """A 5G core, and where its two halves run and attach.

    The core is not a single placement: it is a control plane (AMF, SMF, NRF,
    NSSF, AUSF, UDM, UDR, PCF, MongoDB, webui) that anchors N2, and a UPF that
    anchors N3.  Both are stated explicitly in the file -- the UPF is never
    inferred from whichever node happens to host the radio, because that made
    the config say one thing and the cluster do another.

    Each half also says WHERE it joins the emulated fabric: ``amf_attach`` and
    ``upf_attach`` hold a switch name, or ``None`` for direct (no fabric on that
    plane -- the NF stays on the core's own subnets and the gNBs reach it over
    the node NICs).  The two planes are independent, so a core may, for example,
    carry control traffic through a high-latency emulated path while its user
    plane stays direct.
    """

    id: str
    namespace: str
    #: Node running the control-plane NFs.  Its ``cni_iface`` carries the AMF's
    #: N2 macvlan.
    control_node: str | None
    #: Node running the UPF.  Its ``cni_iface`` carries the UPF's N3 macvlan.
    #: Defaults to ``control_node``, i.e. the whole core in one place.
    upf_node: str | None
    #: Switch the AMF's N2 host attaches to, or ``None`` for direct.
    amf_attach: str | None = None
    #: Switch the UPF's N3 host attaches to, or ``None`` for direct.
    upf_attach: str | None = None
    #: First host offset, inside this core's N2/N3 blocks, that a DIRECT-mode
    #: gNB may use; each radio of the core takes the next one.  ``None`` keeps
    #: the default (``addressing.GNB_DIRECT_HOST``).
    #:
    #: It exists because the core's subnets are not necessarily empty: another
    #: testbed, a physical gNB or a machine left running on the site's L2 can
    #: already own an address there.  Nothing in the cluster can see such a
    #: host (it is not a pod, so no pod/NAD/netns query finds it), and a
    #: duplicate N2 address makes Open5GS refuse the second NG Setup from that
    #: address -- the gNB then never attaches.  Moving this start is the
    #: supported way out; the value must stay inside the block and clear of the
    #: AMF/UPF/gateway offsets.  `runner preflight` probes these addresses on
    #: the L2 before an apply and refuses one that already answers.
    direct_host_start: int | None = None

    @property
    def amf_via_transport(self) -> bool:
        return self.amf_attach is not None

    @property
    def upf_via_transport(self) -> bool:
        return self.upf_attach is not None

    @property
    def via_transport(self) -> bool:
        """True when either plane uses the fabric (kept for callers that only
        need "is this core behind the transport at all")."""
        return self.amf_via_transport or self.upf_via_transport


class GnbKind(StrEnum):
    """The gNB **software**: which implementation a ``gnbs[]`` entry deploys.

    One gNB per entry, but not one implementation forever: OCUDU is the
    reference today, UERANSIM is the simulated fleet, OpenAirInterface is the
    intended alternative.  The value selects the renderer (chart values, image,
    config-file format) and the Deployment the gates look for, so adding an
    implementation is a new module plus an entry in :data:`SUPPORTED_GNB_KINDS`
    -- nothing else in the runner needs to know which one is running.
    """

    OCUDU = "ocudu"
    UERANSIM = "ueransim"
    OAI = "oai"


class GnbSplit(StrEnum):
    """Where the CU/DU boundary sits.

    ``monolithic`` runs CU and DU in one process, which is what the testbed
    does today.  ``cu-du`` separates them into the three O-RAN functions the
    upstream charts implement -- CU-CP, CU-UP and DU -- which adds two
    interfaces (F1 between CU and DU, E1 between the two CU halves) and one
    Deployment per function, each on the node named for it under ``nodes:``.
    """

    MONOLITHIC = "monolithic"
    CU_DU = "cu-du"


class RadioFrontend(StrEnum):
    """How the radio front end is attached to the gNB.

    ``oran`` is a radio unit on a 7.2 split: the gNB binds an SR-IOV VF to DPDK
    and speaks OFH to an external O-RU.  ``usrp`` is an SDR on the host instead:
    no VF, no O-RU, different clock/gain handling.
    """

    ORAN = "oran"
    USRP = "usrp"


#: What the runner can actually deploy TODAY.
#:
#: The schema accepts every value above -- a scenario can be written before the
#: code catches up -- but an entry naming an unimplemented option is REFUSED at
#: parse time, with a message saying what this runner does deploy.  The
#: alternative (quietly rendering the OCUDU monolithic gNB anyway) would bring up
#: something the file does not describe, and the first symptom would be a cell
#: that starts and never carries traffic.
SUPPORTED_GNB_KINDS: tuple[GnbKind, ...] = (GnbKind.OCUDU, GnbKind.UERANSIM)
SUPPORTED_GNB_SPLITS: tuple[GnbSplit, ...] = (GnbSplit.MONOLITHIC, GnbSplit.CU_DU)
SUPPORTED_RADIO_FRONTENDS: tuple[RadioFrontend, ...] = (RadioFrontend.ORAN,)

#: The nodes a split gNB places a function on, in the order they are started:
#: CU-CP first (the DU dials its F1-C endpoint), then CU-UP (which dials the
#: CU-CP's E1 endpoint), then the DU (which dials both).
SPLIT_ROLES: tuple[str, ...] = ("cu_cp", "cu_up", "du")


def _choice(
    value: Any,
    enum_type: type[StrEnum],
    where: str,
    implemented: tuple[StrEnum, ...],
) -> Any:
    """Parse one selector, distinguishing "typo" from "not implemented yet"."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: expected a string, got {value!r}")
    try:
        choice = enum_type(value.strip().lower())
    except ValueError:
        known = ", ".join(sorted(member.value for member in enum_type))
        raise ConfigError(f"{where}: {value!r} is not one of: {known}") from None
    if choice not in implemented:
        ready = ", ".join(sorted(member.value for member in implemented))
        raise ConfigError(
            f"{where}: {choice.value!r} is recognised but not implemented yet; "
            f"this runner can deploy: {ready}"
        )
    return choice


@dataclass(frozen=True)
class Radio:
    """One cell, and the hardware its fronthaul runs on.

    The hardware is per RADIO, not per node: a machine can host two gNBs on two
    NICs (or two VFs of one NIC), so ``pf``/``vf_pci``/``sriov_resource``/``ru_mac``
    belong here.  Keeping them at node level is what forced "one gNB per node".

    A simulated gNB (``kind: ueransim``) has no radio hardware and no gNB
    identity of its own: UERANSIM derives the gNB id from the position of the
    entry inside its release, so ``gnb_id``/``pci`` are ``None`` there and the
    config refuses them rather than keeping a second, wrong identity.
    """

    plmn: Plmn
    tac: int
    gnb_id: int | None
    pci: int | None
    slices: tuple[int, ...]
    #: How the radio front end is attached.  See :class:`RadioFrontend`.
    frontend: RadioFrontend = RadioFrontend.ORAN
    #: The NIC (PF) on the node that carries this radio's fronthaul.  Two radios
    #: on one node name different PFs -- or the same PF with different VFs.
    pf: str | None = None
    #: The SR-IOV VF this gNB binds to DPDK.
    vf_pci: str | None = None
    #: Extended resource the VF is exposed as (``SriovNetworkNodePolicy``).
    sriov_resource: str | None = None
    #: MAC presented to the O-RU.
    ru_mac: str | None = None
    #: NR-ARFCN of the cell centre -- the value OCUDU actually tunes to
    #: (623334 = 3350.01 MHz in n78).  ``None`` keeps the chart's value.
    dl_arfcn: int | None = None
    #: NR operating band of the cell (78 = n78).  It has to agree with
    #: ``dl_arfcn``; the runner cannot derive one from the other, so a site
    #: that moves the cell to another band states both.  ``None`` keeps the
    #: chart's value.
    band: int | None = None


@dataclass(frozen=True)
class Ues:
    """The simulated UEs one (simulated) gNB serves.

    ``count`` is per gNB, not per entry: a ``count: 3`` group deploys three
    gNBs, each with its own IMSI block, so scaling the fleet does not resize
    the UEs of the gNBs that already exist.
    """

    count: int
    pod_size: int


@dataclass(frozen=True)
class Gnb:
    id: str
    namespace: str
    node: str
    core: str
    radio: Radio
    #: Which gNB software this entry deploys.  See :class:`GnbKind`.
    kind: GnbKind = GnbKind.OCUDU
    #: Where the CU/DU boundary is.  See :class:`GnbSplit`.
    split: GnbSplit = GnbSplit.MONOLITHIC
    #: Node hosting the CU-CP, or ``None`` for a monolithic gNB.  A split gNB
    #: states it under ``nodes:``; the CU halves need nothing from the host, so
    #: anywhere in the cluster will do.
    cu_cp_node: str | None = None
    #: Node hosting the CU-UP, or ``None`` for a monolithic gNB.
    cu_up_node: str | None = None
    #: Switch the N2 path enters the emulated fabric on, or ``None`` for direct.
    attach_n2: str | None = None
    #: Switch the N3 path enters the emulated fabric on, or ``None`` for direct.
    attach_n3: str | None = None
    #: Simulated UEs served by this gNB.  Only a simulated gNB has any.
    ues: Ues | None = None
    #: Per-gNB traffic override for the simulator (``traffic`` in the entry).
    #: Only a simulated gNB has any; validated against the chart's keys.
    traffic: Mapping[str, Any] | None = None
    #: OCUDU build inputs for this gNB.  Present exactly when ``kind`` is
    #: :attr:`GnbKind.OCUDU`; ``None`` for a simulated gNB.
    ocudu: Ocudu | None = None

    @property
    def simulated(self) -> bool:
        return self.kind is GnbKind.UERANSIM

    @property
    def is_split(self) -> bool:
        return self.split is GnbSplit.CU_DU

    @property
    def du_node(self) -> str:
        """The node that hosts the radio.

        ``node`` names it in both modes: a DU is the only function with
        hardware, so it is the one placement a monolithic gNB has too.
        """
        return self.node

    @property
    def split_nodes(self) -> Mapping[str, str]:
        """Every node this gNB places a function on, keyed by function.

        Monolithic collapses to one entry -- the pod runs both halves -- so
        callers that only validate "is this node declared" do not have to
        special-case the split.
        """
        if not self.is_split:
            return {"gnb": self.node}
        # Config validation guarantees both are set for `split: cu-du`.
        return {
            "cu_cp": self.cu_cp_node or self.node,
            "cu_up": self.cu_up_node or self.node,
            "du": self.node,
        }


@dataclass(frozen=True)
class Nori:
    """The ns-3 based RAN emulator (NORI), an OPTIONAL alternative radio.

    It speaks E2 to the same near-RT RIC as the real gNB, so the only cluster
    facts it needs are where it runs and how it is started.

    ``command``/``args`` are the container's, verbatim: which scenario to run,
    how long for, at what log level -- that is the scenario author's business,
    not this runner's.  The E2 target is the ONE exception: it is the RIC
    Service's ClusterIP, re-allocated on every RIC re-install, so it is appended
    at render time (see :func:`runner.render.nori.render`) and is rejected if it
    appears in ``args``.
    """

    enabled: bool
    namespace: str
    node: str | None
    command: tuple[str, ...]
    args: tuple[str, ...]


@dataclass(frozen=True)
class Pair:
    """A gNB and the core it serves — the unit the address plan works on."""

    ordinal: int
    gnb: Gnb
    core: Core

    @property
    def id(self) -> str:
        return f"{self.gnb.id}->{self.core.id}"


@dataclass(frozen=True)
class Testbed:
    cluster: Cluster
    nodes: Mapping[str, NodeFacts]
    transport: Transport
    cores: tuple[Core, ...]
    gnbs: tuple[Gnb, ...]
    nori: Nori
    xapps: tuple[str, ...] = ()
    #: rApp ids, deployed through the Non-Rt RIC rAppManager.  Kept after the
    #: xApps: an rApp publishes A1 policies, so its consumer must exist first.
    rapps: tuple[str, ...] = ()
    argo_enabled: bool = True
    argo_cron: bool = False
    argo_schedule: str = DEFAULT_ARGO_SCHEDULE
    argo_deadline_seconds: int = ARGO_RUN_CEILING_SECONDS
    source: Path | None = None
    warnings: tuple[str, ...] = field(default=())

    # -- lookups ---------------------------------------------------------- //
    def core(self, core_id: str) -> Core:
        for core in self.cores:
            if core.id == core_id:
                return core
        raise ConfigError(f"unknown core {core_id!r}")  # pragma: no cover

    def gnb(self, gnb_id: str) -> Gnb:
        for gnb in self.gnbs:
            if gnb.id == gnb_id:
                return gnb
        raise ConfigError(f"unknown gNB {gnb_id!r}")  # pragma: no cover

    def cni_iface(self, node: str) -> str:
        try:
            return self.nodes[node].cni_iface
        except KeyError:  # pragma: no cover - guarded by validation
            raise ConfigError(f"node {node!r} is not declared under `nodes:`") from None

    def pairs(self) -> tuple[Pair, ...]:
        """gNB/core pairs, in file order, numbered from 1.

        The ordinal drives the whole address plan, so it must be stable: it is
        the position of the gNB in ``gnbs:``, not a sorted or hashed value.
        """
        return tuple(
            Pair(ordinal=i, gnb=gnb, core=self.core(gnb.core))
            for i, gnb in enumerate(self.gnbs, start=1)
        )


# --------------------------------------------------------------------------- //
# Parsing helpers
# --------------------------------------------------------------------------- //


def _require_mapping(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping, got {type(value).__name__}")
    return value


def _reject_unknown(data: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(
            f"{where}: unknown key(s) {', '.join(repr(k) for k in unknown)}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )


def _require(data: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in data or data[key] is None:
        raise ConfigError(f"{where}.{key}: required key is missing")
    return data[key]


def _as_int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: expected an integer, got {value!r}")
    return value


def _as_bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: expected true/false, got {value!r}")
    return value


def _as_str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: expected a non-empty string, got {value!r}")
    return value.strip()


def _as_arfcn(value: Any, where: str) -> int:
    """An NR-ARFCN: 0..3279165 (3GPP TS 38.104, section 5.4.2.1)."""
    arfcn = _as_int(value, where)
    if not 0 <= arfcn <= 3_279_165:
        raise ConfigError(
            f"{where}: {arfcn} is outside the NR-ARFCN range 0..3279165"
        )
    return arfcn


def _as_band(value: Any, where: str) -> int:
    """An NR operating band number, n1..n256."""
    band = _as_int(value, where)
    if not 1 <= band <= 256:
        raise ConfigError(f"{where}: {band} is not an NR band number (1..256)")
    return band


#: Why each real-radio key is refused on a simulated gNB.  Used verbatim in the
#: error, so the message says what the runner would otherwise have ignored.
_SIMULATED_REFUSAL = {
    "frontend": "radio front end (it sends NGAP/GTP-U over ordinary sockets)",
    "pf": "fronthaul NIC",
    "vf_pci": "SR-IOV VF",
    "sriov_resource": "SR-IOV resource",
    "ru_mac": "radio unit MAC",
    "dl_arfcn": "cell centre of its own (the UERANSIM chart fixes it)",
    "band": "operating band of its own (the UERANSIM chart fixes it)",
    "gnb_id": "identity of its own (UERANSIM derives it from its position in "
    "the release)",
    "pci": "cell identity of its own (UERANSIM derives it from its position in "
    "the release)",
}


def _as_cron(value: Any, where: str) -> str:
    """A cron expression Argo can schedule, checked before it reaches the CRD.

    The controller validates lazily: a malformed expression is accepted by
    ``kubectl apply`` and only fails when the CronWorkflow is evaluated — long
    after the apply has printed "configured", and looking like a loop that
    simply never fires.  So the shape is checked here instead.
    """
    schedule = _as_str(value, where).strip()
    if schedule.startswith("@"):
        if schedule in _CRON_DESCRIPTOR or _CRON_EVERY.match(schedule):
            return schedule
        raise ConfigError(
            f"{where}: {value!r} is not a cron descriptor. Use "
            f"{', '.join(sorted(_CRON_DESCRIPTOR))} or '@every 10m'."
        )
    fields = schedule.split()
    if len(fields) != 5:
        raise ConfigError(
            f"{where}: {value!r} has {len(fields)} field(s); a cron expression "
            f"needs exactly 5 (minute hour day-of-month month day-of-week), "
            f"e.g. '*/10 * * * *' for every 10 minutes"
        )
    for field in fields:
        if not _CRON_FIELD.match(field):
            raise ConfigError(
                f"{where}: {field!r} in {value!r} is not a valid cron field"
            )
    return schedule


# --------------------------------------------------------------------------- //
# Section parsers
# --------------------------------------------------------------------------- //


def _parse_cluster(raw: Any) -> Cluster:
    data = _require_mapping(raw, "cluster")
    _reject_unknown(
        data,
        {"registry", "access_ip", "argo_node", "influx_bucket", "chartmuseum_port"},
        "cluster",
    )
    registry = _as_str(_require(data, "registry", "cluster"), "cluster.registry")
    if ":" not in registry:
        raise ConfigError(
            "cluster.registry: expected host:port (e.g. 192.0.2.10:32000), "
            f"got {registry!r}"
        )
    # Users reach NodePorts on one address; it is almost always the registry
    # host, so do not make them repeat it.
    access_ip = _as_str(
        data.get("access_ip") or registry.rsplit(":", 1)[0], "cluster.access_ip"
    )
    argo_node = data.get("argo_node")
    # Only an ABSENT key falls back to the documented default: an explicitly
    # empty value is a typo, and silently writing KPI to a different bucket is
    # exactly the failure this key exists to prevent.
    bucket_raw = data.get("influx_bucket")
    influx_bucket = (
        DEFAULT_INFLUX_BUCKET
        if bucket_raw is None
        else _as_str(bucket_raw, "cluster.influx_bucket")
    )
    chartmuseum_raw = data.get("chartmuseum_port")
    chartmuseum_port = (
        DEFAULT_CHARTMUSEUM_PORT
        if chartmuseum_raw is None
        else _as_int(chartmuseum_raw, "cluster.chartmuseum_port")
    )
    if not 1 <= chartmuseum_port <= 65535:
        raise ConfigError(
            f"cluster.chartmuseum_port: {chartmuseum_port} is not a TCP port"
        )
    return Cluster(
        registry=registry,
        access_ip=access_ip,
        argo_node=_as_str(argo_node, "cluster.argo_node") if argo_node else None,
        influx_bucket=influx_bucket,
        chartmuseum_port=chartmuseum_port,
    )


#: Build targets for ``gnbs[].ocudu.march``. The OCUDU CI publishes the
#: avx512 family as x86-64-v4 and the avx2 family as x86-64-v3, so these two
#: names keep the local builds comparable to what the project tests.
_OCUDU_MARCH = {"x86-64-v3": "x86-64-v3", "x86-64-v4": "x86-64-v4", "auto": "auto"}
_OCUDU_BUILD = {"auto", "always", "never"}


def _parse_ocudu_source(raw: Any, where: str) -> OcuduSource:
    """Parse one ``sources.<component>`` revision (tag XOR commit)."""
    data = _require_mapping(raw, where)
    _reject_unknown(data, {"tag", "commit"}, where)
    has_tag = "tag" in data
    has_commit = "commit" in data
    if has_tag == has_commit:
        raise ConfigError(f"{where}: give exactly one of `tag` or `commit`")
    if has_tag:
        return OcuduSource(tag=_as_str(data["tag"], f"{where}.tag"))
    commit = _as_str(data["commit"], f"{where}.commit")
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit):
        raise ConfigError(
            f"{where}.commit: {commit!r} is not a git commit hash "
            "(4 to 64 hexadecimal characters)"
        )
    return OcuduSource(commit=commit)


#: ``cell_cfg`` leaves the runner derives from elsewhere in the scenario.  An
#: override of one of these would be overwritten by the runner's own value on
#: the way out (the radio block wins), so it is refused rather than silently
#: dropped.
_RESERVED_CELL_CFG_LEAVES = {
    "dl_arfcn": "gnbs[].radio.dl_arfcn",
    "band": "gnbs[].radio.band",
    "pci": "gnbs[].radio.pci",
    "plmn": "gnbs[].radio.plmn",
    "tac": "gnbs[].radio.tac",
    "slicing": "gnbs[].radio.slices",
}


def _parse_ocudu_config(raw: Any, where: str) -> dict[str, Any]:
    """Parse ``ocudu.config``: OCUDU parameters to overwrite the defaults.

    The block is deliberately free-form below ``cell_cfg`` -- the OCUDU key
    names are the interface, so a parameter the runner does not know about is
    still expressible.  Which paths can actually reach the gNB is decided by
    the renderer (``runner/render/cell_overrides.py``), which fails loudly on a
    leaf the O1 datastore cannot carry.
    """
    if raw is None:
        return {}
    data = _require_mapping(raw, where)
    _reject_unknown(data, {"cell_cfg"}, where)
    if "cell_cfg" not in data:
        return {}
    cell = _require_mapping(data["cell_cfg"], f"{where}.cell_cfg")
    for key in sorted(cell):
        if key in _RESERVED_CELL_CFG_LEAVES:
            raise ConfigError(
                f"{where}.cell_cfg.{key}: the runner sets this from "
                f"{_RESERVED_CELL_CFG_LEAVES[key]}; change it there instead of "
                f"overriding it here"
            )
    return {"cell_cfg": cell}


def _parse_gnb_ocudu(raw: Any, where: str, split: GnbSplit) -> Ocudu:
    """Parse the per-gNB ``ocudu:`` block (build policy + per-function refs)."""
    if raw is None:
        raise ConfigError(
            f"{where}: required for a `kind: ocudu` gNB; specify `build`, "
            "`march` (optional) and `sources` for each function and O1 sidecar"
        )
    data = _require_mapping(raw, where)
    _reject_unknown(data, {"build", "march", "sources", "config"}, where)

    march = _as_str(data.get("march", "auto"), f"{where}.march").lower()
    if march not in _OCUDU_MARCH:
        raise ConfigError(
            f"{where}.march: {march!r} is not one of {', '.join(sorted(_OCUDU_MARCH))}"
        )
    build = _as_str(data.get("build", "auto"), f"{where}.build").lower()
    if build not in _OCUDU_BUILD:
        raise ConfigError(
            f"{where}.build: {build!r} is not one of {', '.join(sorted(_OCUDU_BUILD))}"
        )

    expected = required_components(split.value)
    sources_raw = _require_mapping(_require(data, "sources", where), f"{where}.sources")
    _reject_unknown(sources_raw, set(expected), f"{where}.sources")
    missing = [role for role in expected if role not in sources_raw]
    if missing:
        raise ConfigError(
            f"{where}.sources: missing source(s) {', '.join(missing)}; "
            f"a `split: {split.value}` gNB requires: {', '.join(expected)}"
        )
    sources = {
        role: _parse_ocudu_source(sources_raw[role], f"{where}.sources.{role}")
        for role in expected
    }
    return Ocudu(
        build=build,
        march=_OCUDU_MARCH[march],
        sources=sources,
        config=_parse_ocudu_config(data.get("config"), f"{where}.config"),
    )


def _parse_nodes(raw: Any) -> dict[str, NodeFacts]:
    data = _require_mapping(raw, "nodes")
    nodes: dict[str, NodeFacts] = {}
    for name, facts_raw in data.items():
        where = f"nodes.{name}"
        facts = _require_mapping(facts_raw, where)
        # PTP used to live here (and before that, a free-standing `ptp_iface`).
        # Both spellings now point at the NIC block, which is the only place that
        # knows which interface the settings belong to.  Checked BEFORE the
        # generic unknown-key rejection so the message says where to move it.
        for retired in ("ptp", "ptp_iface"):
            if retired in facts:
                raise ConfigError(
                    f"{where}.{retired}: PTP is declared on the NIC it applies "
                    f"to -- use `{where}.nics.<interface>.ptp`"
                )
        _reject_unknown(
            facts,
            {
                "cni_iface",
                "dpdk_pci",
                "sriov_resource",
                "ru_mac",
                "nics",
            },
            where,
        )
        raw_nics = facts.get("nics") or {}
        _require_mapping(raw_nics, f"{where}.nics")
        nics: dict[str, NicTuning] = {}
        for pf_key, block in raw_nics.items():
            pf_name = _as_str(pf_key, f"{where}.nics[]")
            if not pf_name.strip():
                raise ConfigError(
                    f"{where}.nics: the key must be the PF interface name "
                    f"(e.g. ens1f0), not an empty string"
                )
            nics[pf_name] = _parse_nic(block, f"{where}.nics.{pf_name}")
        nodes[name] = NodeFacts(
            name=name,
            cni_iface=_as_str(_require(facts, "cni_iface", where), f"{where}.cni_iface"),
            dpdk_pci=facts.get("dpdk_pci"),
            sriov_resource=facts.get("sriov_resource"),
            ru_mac=facts.get("ru_mac"),
            nics=nics,
        )
    return nodes


#: `ethtool -G` accepts at most the driver's maximum, but anything above this is
#: certainly a typo rather than a big buffer.
MAX_RING = 16384


def _parse_ptp(raw: Any, where: str) -> PtpSettings:
    data = _require_mapping(raw, where)
    _reject_unknown(
        data,
        {
            "role",
            "domain",
            "transport",
            "profile",
            "offset_limit_ns",
            "ntp_assist",
            "clock_class",
        },
        where,
    )

    role = _parse_ptp_role(
        data.get("role", PtpRole.RECEIVER.value), f"{where}.role"
    )

    domain = _as_int(data.get("domain", 24), f"{where}.domain")
    if not 0 <= domain <= 127:
        raise ConfigError(f"{where}.domain: {domain} is out of range (0..127)")

    transport = _as_str(
        data.get("transport", "L2"), f"{where}.transport"
    ).upper()
    if transport not in {"L2", "UDPV4", "UDPV6"}:
        raise ConfigError(
            f"{where}.transport: {transport!r} is not one of L2, UDPv4, UDPv6"
        )
    # The chart renders this verbatim into linuxptp.cfg, which spells them
    # L2/UDPv4/UDPv6 -- keep the canonical spelling there.
    transport = {"L2": "L2", "UDPV4": "UDPv4", "UDPV6": "UDPv6"}[transport]

    # offsetFromMaster is what the chart's readiness probe watches, and only a
    # receiver ever has one.  Refusing it on a transmitter keeps a knob that
    # would be silently ignored out of a config that otherwise says what it
    # means.
    if role is PtpRole.TRANSMITTER and "offset_limit_ns" in data:
        raise ConfigError(
            f"{where}.offset_limit_ns: only a receiver has an offsetFromMaster; "
            f"drop it for `role: transmitter` (readiness becomes the port state)"
        )
    offset = _as_int(
        data.get("offset_limit_ns", DEFAULT_PTP_OFFSET_LIMIT_NS),
        f"{where}.offset_limit_ns",
    )
    if offset <= 0:
        raise ConfigError(
            f"{where}.offset_limit_ns: {offset} must be > 0 (it is a threshold,"
            f" and a readiness probe fails on it)"
        )

    ntp_assist = data.get("ntp_assist", False)
    if not isinstance(ntp_assist, bool):
        raise ConfigError(f"{where}.ntp_assist: expected true or false")

    # clockClass is a property of the clock we ANNOUNCE, so it belongs to the
    # transmitting side only.  6 = primary reference; 248 is the standard's
    # "slave-only" class and a receiver is entitled to ignore an announce that
    # carries it.
    if role is PtpRole.RECEIVER:
        if "clock_class" in data:
            raise ConfigError(
                f"{where}.clock_class: a receiver announces nothing about "
                f"itself; drop it or set `role: transmitter`"
            )
        clock_class = None
    else:
        clock_class = _as_int(
            data.get("clock_class", DEFAULT_PTP_CLOCK_CLASS),
            f"{where}.clock_class",
        )
        if not 0 <= clock_class <= 127:
            raise ConfigError(
                f"{where}.clock_class: {clock_class} is not a class a receiver "
                f"would follow as a clock source (0..127 only; 248 is the "
                f"standard's 'slave-only' class, and a receiver may ignore an "
                f"announce that carries it)"
            )

    return PtpSettings(
        role=role,
        domain=domain,
        transport=transport,
        profile=_as_str(data.get("profile", "G.8275.x"), f"{where}.profile"),
        offset_limit_ns=offset,
        ntp_assist=ntp_assist,
        clock_class=clock_class,
    )


def _parse_ptp_role(raw: Any, where: str) -> PtpRole:
    value = _as_str(raw, where).strip().lower()
    try:
        return PtpRole(value)
    except ValueError:
        raise ConfigError(
            f"{where}: {raw!r} is not one of receiver, transmitter "
            f"(`transmitter` makes this node the source of time for the link)"
        ) from None


def _parse_nic(raw: Any, where: str) -> NicTuning:
    data = _require_mapping(raw, where)
    _reject_unknown(data, {"ring", "vfs", "ptp"}, where)
    ptp = data.get("ptp")
    if ptp is not None:
        ptp = _parse_ptp(ptp, f"{where}.ptp")
    ring = _require_mapping(data.get("ring") or {}, f"{where}.ring")
    _reject_unknown(ring, {"rx", "tx"}, f"{where}.ring")

    def _ring(key: str) -> int | None:
        if key not in ring:
            return None
        value = _as_int(ring[key], f"{where}.ring.{key}")
        if not 1 <= value <= MAX_RING:
            raise ConfigError(
                f"{where}.ring.{key}: {value} is out of range (1..{MAX_RING})"
            )
        return value

    vfs: list[VfSettings] = []
    raw_vfs = data.get("vfs") or []
    if not isinstance(raw_vfs, list):
        raise ConfigError(f"{where}.vfs: expected a list")
    seen: set[int] = set()
    for index, item in enumerate(raw_vfs):
        item_where = f"{where}.vfs[{index}]"
        entry = _require_mapping(item, item_where)
        _reject_unknown(entry, {"index", "mac", "vlan", "spoofchk", "trust", "mtu"}, item_where)
        vf_index = _as_int(_require(entry, "index", item_where), f"{item_where}.index")
        if vf_index < 0:
            raise ConfigError(f"{item_where}.index: must be >= 0, got {vf_index}")
        if vf_index in seen:
            raise ConfigError(f"{item_where}.index: VF {vf_index} is declared twice")
        seen.add(vf_index)
        mac = entry.get("mac")
        if mac is not None:
            mac = _as_str(mac, f"{item_where}.mac").lower()
            if not MAC_RE.match(mac):
                raise ConfigError(
                    f"{item_where}.mac: {mac!r} is not a MAC address (aa:bb:cc:dd:ee:ff)"
                )
        vlan = entry.get("vlan")
        if vlan is not None:
            vlan = _as_int(vlan, f"{item_where}.vlan")
            if not 0 <= vlan <= 4094:
                raise ConfigError(
                    f"{item_where}.vlan: {vlan} is out of range (0..4094, 0 = untagged)"
                )
        mtu = entry.get("mtu")
        if mtu is not None:
            mtu = _as_int(mtu, f"{item_where}.mtu")
            if not 576 <= mtu <= 9216:
                raise ConfigError(f"{item_where}.mtu: {mtu} is out of range (576..9216)")
        vfs.append(
            VfSettings(
                index=vf_index,
                mac=mac,
                vlan=vlan,
                spoofchk=(
                    _as_bool(entry["spoofchk"], f"{item_where}.spoofchk")
                    if "spoofchk" in entry
                    else None
                ),
                trust=(
                    _as_bool(entry["trust"], f"{item_where}.trust")
                    if "trust" in entry
                    else None
                ),
                mtu=mtu,
            )
        )
    return NicTuning(
        ring_rx=_ring("rx"),
        ring_tx=_ring("tx"),
        vfs=tuple(vfs),
        ptp=ptp,
    )


def _parse_transport(raw: Any) -> Transport:
    data = _require_mapping(raw, "transport")
    _reject_unknown(data, {"enabled", "namespace", "node", "topology"}, "transport")
    enabled = _as_bool(data.get("enabled", True), "transport.enabled")
    node = data.get("node")
    topology = data.get("topology")
    if enabled and topology is None:
        # No built-in fabric: the switches an `attach` may name and the
        # addresses the generated gateways must avoid both come from this file.
        raise ConfigError(
            "transport.topology: required when transport.enabled is true. Name "
            "the topology document the emulated network is built from (e.g. "
            "'ka6g-reference.json'; see the topologies/ directory)."
        )
    if topology is not None:
        name = _as_str(topology, "transport.topology")
        # A disabled transport ignores `attach` and `topology` so that one line
        # turns the emulated network off without deleting the attachment plan;
        # a file that cannot be read is still reported here, because enabling
        # the transport later must not be the moment it fails.
        fabric.load(name)
        topology = name
    return Transport(
        enabled=enabled,
        namespace=_as_str(data.get("namespace", "tp-net"), "transport.namespace"),
        node=_as_str(node, "transport.node") if node else None,
        topology=topology,
    )


def _parse_attach_value(
    value: Any, where: str, enabled: bool, switches: tuple[str, ...]
) -> str | None:
    """One attachment point: a fabric switch, or ``direct`` (``None``).

    With the transport network disabled nothing can attach to it, so every
    value -- a switch name included -- resolves to direct.  That is what lets a
    scenario keep its attachment plan and turn the emulated network off with one
    line; :func:`_validate` reports it once.
    """
    name = _as_str(value, where)
    if not enabled or name == ATTACH_DIRECT:
        return None
    if name not in switches:
        raise ConfigError(
            f"{where}: {name!r} is not a switch of the emulated fabric. Use one "
            f"of {', '.join(switches)}, or {ATTACH_DIRECT!r} to bypass it."
        )
    return name


def _parse_attach(
    raw: Any,
    where: str,
    *,
    enabled: bool,
    planes: tuple[str, str],
    switches: tuple[str, ...],
) -> tuple[str | None, str | None]:
    """Normalise an ``attach`` block into one value per plane.

    Three shapes are accepted, so the common cases stay short:

    ``attach: s3``          both planes enter the fabric at ``s3``
    ``attach: direct``      neither plane uses the fabric
    ``attach: {n2: s1, n3: direct}``  one value per plane

    There is **no default**: with a topology that comes from a file, guessing a
    switch would either fail late or attach a path somewhere the scenario did
    not ask for.  When the transport network is disabled nothing can attach to
    it, so ``attach`` may be omitted and any value -- a switch name included --
    resolves to direct; :func:`_validate` says so once.
    """
    if raw is None:
        if enabled:
            raise ConfigError(
                f"{where}: required when transport.enabled is true. Name the "
                f"switch each plane enters the fabric on "
                f"({{{planes[0]}: <switch>, {planes[1]}: <switch>}}, a single "
                f"switch, or {ATTACH_DIRECT!r} to stay off the fabric)."
            )
        return None, None
    if isinstance(raw, str):
        value = _parse_attach_value(raw, where, enabled, switches)
        return value, value
    data = _require_mapping(raw, where)
    _reject_unknown(data, set(planes), where)
    out: list[str | None] = []
    for plane in planes:
        if plane not in data:
            if not enabled:
                out.append(None)
                continue
            raise ConfigError(
                f"{where}.{plane}: required -- name a switch of "
                f"{', '.join(switches)} or {ATTACH_DIRECT!r}"
            )
        out.append(
            _parse_attach_value(data[plane], f"{where}.{plane}", enabled, switches)
        )
    return out[0], out[1]


def _parse_cores(raw: Any, transport: Transport) -> tuple[Core, ...]:
    if raw is None:
        raise ConfigError("cores: required (at least one core must be declared)")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("cores: expected a non-empty list")
    cores: list[Core] = []
    for index, item in enumerate(raw):
        where = f"cores[{index}]"
        data = _require_mapping(item, where)
        _reject_unknown(
            data,
            {
                "id",
                "namespace",
                "node",
                "control_node",
                "upf_node",
                "transport",
                "attach",
                "direct_host_start",
            },
            where,
        )
        core_id = _as_str(_require(data, "id", where), f"{where}.id")
        namespace = _as_str(_require(data, "namespace", where), f"{where}.namespace")
        if "node" in data and "control_node" in data:
            raise ConfigError(
                f"{where}: `node` is the old name of `control_node` -- set one of "
                f"them, not both"
            )
        control = data.get("control_node", data.get("node"))
        upf = data.get("upf_node")
        if "attach" in data and "transport" in data:
            raise ConfigError(
                f"{where}: `transport` is the older spelling of a whole-core "
                f"choice; use `attach` (which can also name one switch per "
                f"plane) and drop `transport`"
            )
        if "transport" in data:
            via_transport = _as_bool(data["transport"], f"{where}.transport")
            if via_transport:
                raise ConfigError(
                    f"{where}.transport: true asks for the emulated network but "
                    f"does not say where it attaches. Use `attach` with the "
                    f"switches from the topology document (or "
                    f"`transport: false` / `attach: {ATTACH_DIRECT}`)."
                )
            amf_attach, upf_attach = _parse_attach(
                ATTACH_DIRECT,
                f"{where}.transport",
                enabled=transport.enabled,
                planes=("amf", "upf"),
                switches=transport.switches if transport.enabled else (),
            )
        else:
            amf_attach, upf_attach = _parse_attach(
                data.get("attach"),
                f"{where}.attach",
                enabled=transport.enabled,
                planes=("amf", "upf"),
                switches=transport.switches if transport.enabled else (),
            )
        control_node = _as_str(control, f"{where}.control_node") if control else None
        cores.append(
            Core(
                id=core_id,
                namespace=namespace,
                control_node=control_node,
                # A core with no explicit UPF node runs entirely where the
                # control plane runs -- the config says it, so the cluster does it.
                upf_node=(
                    _as_str(upf, f"{where}.upf_node") if upf else control_node
                ),
                amf_attach=amf_attach,
                upf_attach=upf_attach,
                direct_host_start=(
                    _as_int(
                        data["direct_host_start"], f"{where}.direct_host_start"
                    )
                    if data.get("direct_host_start") is not None
                    else None
                ),
            )
        )
    return tuple(cores)


def _parse_radio(raw: Any, where: str, *, simulated: bool) -> Radio:
    data = _require_mapping(raw if raw is not None else {}, where)
    hardware_keys = {
        "frontend",
        "pf",
        "vf_pci",
        "sriov_resource",
        "ru_mac",
        "dl_arfcn",
        "band",
    }
    identity_keys = {"gnb_id", "pci"}
    allowed = {"plmn", "tac", "slices"}
    allowed |= set() if simulated else hardware_keys | identity_keys
    # Refuse the keys this kind cannot honour instead of ignoring them: a
    # simulated gNB has no fronthaul and derives its identity from its position
    # in the release, so keeping either here would describe something else.
    for key in sorted((hardware_keys | identity_keys) - allowed):
        if key in data:
            raise ConfigError(
                f"{where}.{key}: a simulated gNB has no {_SIMULATED_REFUSAL[key]}; "
                f"remove it (a `kind: ueransim` entry accepts "
                f"{', '.join(sorted(allowed))})"
            )
    _reject_unknown(data, allowed, where)
    slices_raw = data.get("slices", [1] if simulated else list(DEFAULT_SLICES))
    if not isinstance(slices_raw, list) or not slices_raw:
        raise ConfigError(f"{where}.slices: expected a non-empty list of SSTs")
    slices = tuple(_as_int(sst, f"{where}.slices[]") for sst in slices_raw)
    if len(set(slices)) != len(slices):
        raise ConfigError(f"{where}.slices: duplicate SST values")
    if simulated and slices != (1,):
        # The chart's gNB and UE configs both hardcode `sst: 1`; accepting
        # anything else here would make the core serve a slice the simulator
        # never asks for, which looks like a core fault.
        raise ConfigError(
            f"{where}.slices: a simulated gNB announces SST 1 only (the UERANSIM "
            f"chart's gNB and UE configs are fixed); drop the key or use [1]"
        )
    ru_mac = data.get("ru_mac")
    if ru_mac is not None:
        ru_mac = _as_str(ru_mac, f"{where}.ru_mac").lower()
        if not MAC_RE.match(ru_mac):
            raise ConfigError(
                f"{where}.ru_mac: {ru_mac!r} is not a MAC address (aa:bb:cc:dd:ee:ff)"
            )
    dl_arfcn = (
        _as_arfcn(data["dl_arfcn"], f"{where}.dl_arfcn")
        if "dl_arfcn" in data
        else None
    )
    band = _as_band(data["band"], f"{where}.band") if "band" in data else None
    return Radio(
        plmn=parse_plmn(data.get("plmn", DEFAULT_PLMN), f"{where}.plmn"),
        tac=_as_int(data.get("tac", DEFAULT_TAC), f"{where}.tac"),
        gnb_id=(
            None
            if simulated
            else _as_int(_require(data, "gnb_id", where), f"{where}.gnb_id")
        ),
        pci=None if simulated else _as_int(data.get("pci", 1), f"{where}.pci"),
        slices=slices,
        frontend=(
            RadioFrontend.ORAN
            if simulated
            else _choice(
                data.get("frontend", RadioFrontend.ORAN.value),
                RadioFrontend,
                f"{where}.frontend",
                SUPPORTED_RADIO_FRONTENDS,
            )
        ),
        pf=_as_str(data["pf"], f"{where}.pf") if data.get("pf") else None,
        vf_pci=(
            _as_str(data["vf_pci"], f"{where}.vf_pci") if data.get("vf_pci") else None
        ),
        sriov_resource=(
            _as_str(data["sriov_resource"], f"{where}.sriov_resource")
            if data.get("sriov_resource")
            else None
        ),
        ru_mac=ru_mac,
        dl_arfcn=dl_arfcn,
        band=band,
    )


def _resolve_radio(
    radio: Radio, facts: NodeFacts | None, where: str
) -> Radio:
    """Fill a radio's hardware from the node block when the file still uses the
    old, node-level spelling.

    Before `radio.pf` existed the VF, its resource and the O-RU MAC were node
    facts -- which is exactly what forced "one gNB per node". They are resolved
    here, once, so everything downstream sees one shape.  A file that sets both
    places is refused: two sources for one value is how the UPF placement went
    wrong before.
    """
    if facts is None or radio.frontend is not RadioFrontend.ORAN:
        return radio

    def _pick(mine: str | None, legacy: str | None, field: str) -> str | None:
        if mine and legacy and mine != legacy:
            raise ConfigError(
                f"{where}.radio.{field}: {mine!r} contradicts "
                f"nodes.{facts.name}.{field} ({legacy!r}) -- state it in one place"
            )
        return mine or legacy

    pf = radio.pf
    if pf is None and len(facts.nics) == 1:
        # The old spelling had no PF at all; with a single tuned NIC on the node
        # there is nothing to guess.
        pf = next(iter(facts.nics))
    return replace(
        radio,
        pf=pf,
        vf_pci=_pick(radio.vf_pci, facts.dpdk_pci, "vf_pci"),
        sriov_resource=_pick(radio.sriov_resource, facts.sriov_resource, "sriov_resource"),
        ru_mac=_pick(radio.ru_mac, facts.ru_mac, "ru_mac"),
    )


#: Keys the UERANSIM chart reads under `traffic`.  Kept in one place so a typo in
#: the scenario fails here instead of being silently dropped by the chart.
TRAFFIC_KEYS = {
    "enabled",
    "serverAddress",
    "serverPortBase",
    "bitrate",
    "retrySeconds",
    "connectTimeoutMs",
}


def _parse_ues(raw: Any, where: str) -> Ues:
    data = _require_mapping(raw, where)
    _reject_unknown(data, {"count", "podSize"}, where)
    count = _as_int(data.get("count", 0), f"{where}.count")
    if count < 0:
        raise ConfigError(f"{where}.count: must be >= 0, got {count}")
    # One pod per gNB is the sane default: a large fleet otherwise turns into one
    # pod per UE, and the UE pods are not what this testbed is measuring.
    pod_size = _as_int(data.get("podSize", max(1, count)), f"{where}.podSize")
    if pod_size < 1:
        raise ConfigError(f"{where}.podSize: must be >= 1, got {pod_size}")
    return Ues(count=count, pod_size=pod_size)


def _parse_traffic(raw: Any, where: str) -> Mapping[str, Any]:
    data = _require_mapping(raw, where)
    _reject_unknown(data, TRAFFIC_KEYS, where)
    if "enabled" in data:
        _as_bool(data["enabled"], f"{where}.enabled")
    if data.get("enabled") and not data.get("serverAddress"):
        raise ConfigError(
            f"{where}.serverAddress: required when traffic is enabled (it is the "
            f"iperf3 receiver the simulated UEs send to)"
        )
    return dict(data)


def _parse_placement(
    data: Mapping[str, Any], where: str, *, split: GnbSplit
) -> tuple[str, str | None, str | None]:
    """Resolve which node each function of one gNB runs on.

    ``node`` names the host of a monolithic gNB (both halves in one pod).  A
    split gNB states ``nodes:`` instead -- ``du`` plus either ``cu`` (both CU
    halves on one host) or ``cu_cp``/``cu_up`` separately -- because one scalar
    cannot say three things, and because guessing which of them a bare ``node``
    meant is how a CU ends up scheduled onto the radio host.

    Returns ``(du_node, cu_cp_node, cu_up_node)``; the CU nodes are ``None`` for
    a monolithic gNB.
    """
    raw = data.get("nodes")
    if raw is None:
        if split is GnbSplit.CU_DU:
            raise ConfigError(
                f"{where}.nodes: required for `split: cu-du` -- name the hosts, "
                f"e.g. `nodes: {{cu: <node>, du: <node>}}`, or "
                f"`nodes: {{cu_cp: <node>, cu_up: <node>, du: <node>}}`"
            )
        return _as_str(_require(data, "node", where), f"{where}.node"), None, None

    if split is not GnbSplit.CU_DU:
        raise ConfigError(
            f"{where}.nodes: only a `split: cu-du` gNB places its functions "
            f"separately; a monolithic gNB runs both halves in one pod, so name "
            f"its host with `node`"
        )
    if "node" in data:
        raise ConfigError(
            f"{where}.node: give `nodes:` or `node`, not both -- two sources for "
            f"one placement is how a gNB ends up on the wrong host"
        )
    placement = _require_mapping(raw, f"{where}.nodes")
    _reject_unknown(placement, {"cu", "cu_cp", "cu_up", "du"}, f"{where}.nodes")
    if "du" not in placement:
        raise ConfigError(
            f"{where}.nodes.du: required -- the DU owns the radio hardware, so "
            f"its host is the one placement the gNB cannot infer"
        )
    du = _as_str(placement["du"], f"{where}.nodes.du")
    if "cu" in placement:
        if "cu_cp" in placement or "cu_up" in placement:
            raise ConfigError(
                f"{where}.nodes: `cu` stands for BOTH CU halves; drop it or the "
                f"individual `cu_cp`/`cu_up` entries"
            )
        cu = _as_str(placement["cu"], f"{where}.nodes.cu")
        return du, cu, cu
    missing = [role for role in ("cu_cp", "cu_up") if role not in placement]
    if missing:
        raise ConfigError(
            f"{where}.nodes: {' and '.join(missing)} missing -- a split gNB needs "
            f"both CU halves; use `cu: <node>` to put them on one host"
        )
    return (
        du,
        _as_str(placement["cu_cp"], f"{where}.nodes.cu_cp"),
        _as_str(placement["cu_up"], f"{where}.nodes.cu_up"),
    )


def _parse_gnbs(
    raw: Any, nodes: Mapping[str, NodeFacts], transport: Transport
) -> tuple[Gnb, ...]:
    """Parse ``gnbs[]``, expanding a simulated fleet into individual gNBs.

    A ``kind: ueransim`` entry is a *fleet*: ``count`` simulated gNBs, each with
    its own addresses, its own switch attachment and its own IMSI block.  They
    are expanded here so that everything downstream -- the address plan, the
    topology, the gates' catalog -- sees plain gNBs and never has to know that
    one line of the file produced several of them.  Their ids are
    ``<id>-<n>``, stated rather than implied: a count that changes must rename
    nothing that already exists.
    """
    if raw is None:
        raise ConfigError("gnbs: required (at least one gNB must be declared)")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("gnbs: expected a non-empty list")
    gnbs: list[Gnb] = []
    for index, item in enumerate(raw):
        where = f"gnbs[{index}]"
        data = _require_mapping(item, where)
        _reject_unknown(
            data,
            {
                "id",
                "namespace",
                "node",
                "nodes",
                "core",
                "kind",
                "split",
                "radio",
                "attach",
                "ocudu",
                "count",
                "ues",
                "traffic",
            },
            where,
        )
        kind = _choice(
            data.get("kind", GnbKind.OCUDU.value),
            GnbKind,
            f"{where}.kind",
            SUPPORTED_GNB_KINDS,
        )
        simulated = kind is GnbKind.UERANSIM
        for key in ("count", "ues", "traffic"):
            if key in data and not simulated:
                raise ConfigError(
                    f"{where}.{key}: only a simulated gNB (`kind: ueransim`) has "
                    f"a fleet to size; remove it or set that kind"
                )
        count = _as_int(data.get("count", 1), f"{where}.count")
        if count < 1:
            raise ConfigError(
                f"{where}.count: a simulated gNB group needs at least one gNB"
            )
        ues = (
            _parse_ues(data["ues"], f"{where}.ues")
            if data.get("ues") is not None
            else None
        )
        traffic = (
            _parse_traffic(data["traffic"], f"{where}.traffic")
            if data.get("traffic") is not None
            else None
        )

        split = _choice(
            data.get("split", GnbSplit.MONOLITHIC.value),
            GnbSplit,
            f"{where}.split",
            SUPPORTED_GNB_SPLITS,
        )
        if simulated and split is not GnbSplit.MONOLITHIC:
            raise ConfigError(
                f"{where}.split: a simulated gNB is a single process per cell; "
                f"`monolithic` is the only split a `kind: ueransim` entry has"
            )
        node_name, cu_cp_node, cu_up_node = _parse_placement(data, where, split=split)
        if kind is GnbKind.OCUDU:
            ocudu = _parse_gnb_ocudu(data.get("ocudu"), f"{where}.ocudu", split)
        else:
            if data.get("ocudu") is not None:
                raise ConfigError(
                    f"{where}.ocudu: only a `kind: ocudu` gNB has OCUDU build settings"
                )
            ocudu = None
        radio = _parse_radio(data.get("radio"), f"{where}.radio", simulated=simulated)
        if not simulated:
            radio = _resolve_radio(radio, nodes.get(node_name), where)
        attach_n2, attach_n3 = _parse_attach(
            data.get("attach"),
            f"{where}.attach",
            enabled=transport.enabled,
            planes=("n2", "n3"),
            switches=transport.switches if transport.enabled else (),
        )
        # How this gNB reaches the core is not a choice: every radio owns one
        # interface per plane (see addressing.PairPlan), because forwarding N2
        # and N3 through the transport topology needs a distinct port for each.
        entry_id = _as_str(_require(data, "id", where), f"{where}.id")
        namespace = _as_str(
            _require(data, "namespace", where), f"{where}.namespace"
        )
        core_id = _as_str(_require(data, "core", where), f"{where}.core")

        instances = range(1, count + 1) if simulated else (1,)
        for ordinal in instances:
            gnbs.append(
                Gnb(
                    # A simulated fleet always numbers its members, even a fleet
                    # of one: the id must not change when `count` grows.
                    id=f"{entry_id}-{ordinal}" if simulated else entry_id,
                    namespace=namespace,
                    node=node_name,
                    core=core_id,
                    radio=radio,
                    kind=kind,
                    split=split,
                    cu_cp_node=cu_cp_node,
                    cu_up_node=cu_up_node,
                    attach_n2=attach_n2,
                    attach_n3=attach_n3,
                    ues=ues,
                    traffic=traffic,
                    ocudu=ocudu,
                )
            )
    return tuple(gnbs)


# --------------------------------------------------------------------------- //
# Cross-section validation
# --------------------------------------------------------------------------- //


def _validate(testbed: Testbed) -> list[str]:
    warnings: list[str] = []
    errors: list[str] = []

    # -- OCUDU image identity across gNBs --------------------------------- //
    # The image reference is derived from the component repository plus the
    # source tag; two different source revisions must not collide on it.
    image_origins: dict[str, str] = {}
    for index, gnb in enumerate(testbed.gnbs):
        if gnb.kind is not GnbKind.OCUDU or gnb.simulated or gnb.ocudu is None:
            continue
        for role, source in gnb.ocudu.sources.items():
            key = f"{OCUDU_COMPONENTS[role].repository}:{image_tag_for(source)}"
            origin = f"{source.kind} {source.ref!r}"
            prior = image_origins.get(key)
            if prior is not None and prior != origin:
                errors.append(
                    f"gnbs[{index}].ocudu.sources.{role}: image {key!r} is "
                    f"already produced from {prior}; two source revisions cannot "
                    "share one image tag"
                )
            else:
                image_origins[key] = origin

    # -- node references -------------------------------------------------- //
    for index, gnb in enumerate(testbed.gnbs):
        where = f"gnbs[{index}].radio"
        # A split gNB places three functions, so each of their hosts must be a
        # declared node: the CNI interface of the CU-CP's node is what the N2
        # NAD is built on, and a typo there would otherwise surface as a pod
        # that never schedules.
        for role, host in gnb.split_nodes.items():
            if host not in testbed.nodes:
                errors.append(
                    f"gnbs[{index}].nodes.{role}: {host!r} is not declared under "
                    f"`nodes:` (declared: {', '.join(sorted(testbed.nodes)) or 'none'})"
                )
        if gnb.is_split:
            cu_hosts = {gnb.cu_cp_node, gnb.cu_up_node}
            if cu_hosts == {gnb.du_node}:
                warnings.append(
                    f"gnbs[{index}].nodes: CU and DU share {gnb.du_node!r}; the "
                    f"split then separates the processes, not the hosts"
                )
        if gnb.node not in testbed.nodes:
            errors.append(
                f"gnbs[{index}].node: {gnb.node!r} is not declared under `nodes:`"
                f" (declared: {', '.join(sorted(testbed.nodes)) or 'none'})"
            )
            continue
        if gnb.simulated:
            # A simulator has no fronthaul: its N2/N3 are ordinary pod
            # interfaces, so there is no VF, PF or O-RU to check.
            continue
        if gnb.radio.frontend is not RadioFrontend.ORAN:
            continue
        # An O-RAN fronthaul is one VF of one NIC on that node.  Which NIC is a
        # property of the RADIO: two gNBs on one machine differ by `radio.pf`.
        for field_name, value, why in (
            ("pf", gnb.radio.pf, "the NIC that carries this radio's fronthaul"),
            ("vf_pci", gnb.radio.vf_pci, "the SR-IOV VF OCUDU binds to DPDK"),
            ("sriov_resource", gnb.radio.sriov_resource, "the extended resource the VF is exposed as"),
        ):
            if not value:
                errors.append(f"{where}.{field_name}: required for frontend 'oran' ({why})")

    # The host preparation block exists to feed a radio: it is applied to the
    # host of a gNB, so a node that hosts none is almost certainly a copy/paste.
    # Simulated gNBs are not radios -- they have no NIC to prepare -- so they
    # do not make such a block meaningful.
    gnb_nodes = {gnb.node for gnb in testbed.gnbs if not gnb.simulated}
    for name, facts in testbed.nodes.items():
        if facts.nics and name not in gnb_nodes:
            warnings.append(
                f"nodes.{name}.nics: declared but no gNB runs on {name}; the "
                f"DaemonSet will still be deployed there"
            )

        # PTP interfaces are the NIC blocks that declare it; the interface is the
        # key, so there is nothing else to resolve.
        ptp_ifaces = [pf for pf, nic in facts.nics.items() if nic.ptp]
        if not ptp_ifaces:
            continue
        # PTP exists to lock the radio's clock, so the same reasoning applies as
        # for the NIC block: a node with no gNB gets a warning, not silence.
        if name not in gnb_nodes:
            warnings.append(
                f"nodes.{name}.nics[].ptp: declared but no gNB runs on {name}; "
                f"the synchroniser will still be deployed there"
            )
        if facts.cni_iface in ptp_ifaces:
            errors.append(
                f"nodes.{name}.nics.{facts.cni_iface}.ptp: that is the management "
                f"NIC (`cni_iface`); PTP must run on the synchronisation NIC"
            )
        # One release -> one linuxptp.cfg -> one domain/profile/role for every
        # port.  Two NICs asking for different ones cannot both be honoured.
        first = facts.nics[ptp_ifaces[0]].ptp
        for pf in ptp_ifaces[1:]:
            other = facts.nics[pf].ptp
            for field_name in ("role", "domain", "transport", "profile", "clock_class"):
                if getattr(other, field_name) != getattr(first, field_name):
                    errors.append(
                        f"nodes.{name}.nics.{pf}.ptp.{field_name}: "
                        f"{getattr(other, field_name)!r} differs from "
                        f"{ptp_ifaces[0]} ({getattr(first, field_name)!r}); one "
                        f"node runs a single PTP configuration for all its "
                        f"interfaces"
                    )
        if len(ptp_ifaces) > 1 and first.role is PtpRole.RECEIVER:
            # Chart behaviour, not a preference: phc2sys disciplines one PHC.
            # A transmitting node does not run the receiver-direction phc2sys at
            # all, so the caveat does not apply there.
            warnings.append(
                f"nodes.{name}: {len(ptp_ifaces)} PTP interfaces "
                f"({', '.join(ptp_ifaces)}) share domain {first.domain}; "
                f"phc2sys will discipline only the first ({ptp_ifaces[0]})"
            )
        if first.role is PtpRole.TRANSMITTER and not first.ntp_assist:
            # A transmitter with a free-running oscillator is worse than none:
            # the RU locks onto it and then follows the drift.
            warnings.append(
                f"nodes.{name}.nics.{ptp_ifaces[0]}.ptp: role transmitter with "
                f"no time source -- the PHC free-runs, so the RU would lock to "
                f"a drifting clock; set `ntp_assist: true` (or discipline the "
                f"PHC externally) before trusting it"
            )

    # Radio hardware that two radios on one node would fight over.  A shared VF
    # would have both gNBs bind the same PCI address, so that is refused; a
    # shared PF is legal (one VF each) but worth saying out loud, and two O-RUs
    # answering one MAC is not.
    vf_owner: dict[tuple[str, str], str] = {}
    mac_owner: dict[tuple[str, str], str] = {}
    pf_users: dict[tuple[str, str], list[str]] = {}
    for index, gnb in enumerate(testbed.gnbs):
        radio = gnb.radio
        if radio.vf_pci:
            key = (gnb.node, radio.vf_pci)
            if key in vf_owner:
                errors.append(
                    f"gnbs[{index}].radio.vf_pci: {radio.vf_pci!r} is already "
                    f"bound by {vf_owner[key]!r} on {gnb.node}; give each gNB its"
                    f" own VF"
                )
            else:
                vf_owner[key] = gnb.id
        if radio.ru_mac:
            key = (gnb.node, radio.ru_mac)
            if key in mac_owner:
                errors.append(
                    f"gnbs[{index}].radio.ru_mac: {radio.ru_mac!r} is already "
                    f"used by {mac_owner[key]!r} on {gnb.node}; one O-RU answers "
                    f"one gNB"
                )
            else:
                mac_owner[key] = gnb.id
        if radio.pf:
            pf_users.setdefault((gnb.node, radio.pf), []).append(gnb.id)
    for (node, pf), owners in pf_users.items():
        if len(owners) > 1:
            warnings.append(
                f"gnbs[].radio.pf: {', '.join(owners)} share {pf} on {node}; "
                f"they must use different VFs"
            )
        facts = testbed.nodes.get(node)
        if facts is not None and facts.nics and not facts.nics.get(pf):
            warnings.append(
                f"gnbs[].radio.pf: {pf} ({node}) has no `nodes.{node}.nics.{pf}` "
                f"block; the host NIC will not be prepared for it"
            )
    # The pre-`radio.pf` spelling still parses, but a node block describing
    # hardware now owned by the gNB should be moved to it.
    for name, facts in testbed.nodes.items():
        if facts.dpdk_pci or facts.sriov_resource or facts.ru_mac:
            warnings.append(
                f"nodes.{name}: dpdk_pci/sriov_resource/ru_mac are the old "
                f"spelling; move them under the gNB's `radio:` block"
            )

    for index, core in enumerate(testbed.cores):
        for label, value in (
            ("control_node", core.control_node),
            ("upf_node", core.upf_node),
        ):
            if value and value not in testbed.nodes:
                errors.append(
                    f"cores[{index}].{label}: {value!r} is not declared under `nodes:` "
                    f"(declared: {', '.join(sorted(testbed.nodes)) or 'none'})"
                )
        # A core that serves a radio must say where it runs: both macvlans are
        # bound to a host NIC, so there is nothing to guess.
        if core.control_node is None and any(g.core == core.id for g in testbed.gnbs):
            errors.append(
                f"cores[{index}].control_node: required because a gNB points at "
                f"core {core.id!r} (the AMF's N2 macvlan attaches to that node's "
                f"`cni_iface`)"
            )
    if testbed.transport.enabled:
        if not testbed.transport.node:
            errors.append(
                "transport.node: required when transport.enabled is true "
                "(the Mininet pod owns the macvlan gateways)"
            )
        elif testbed.transport.node not in testbed.nodes:
            errors.append(
                f"transport.node: {testbed.transport.node!r} is not declared under `nodes:`"
            )

    # -- uniqueness ------------------------------------------------------- //
    # A gNB namespace holds one OCUDU release, whose name is fixed, so two real
    # gNBs cannot share one.  Simulated gNBs are different: they are grouped
    # into one release per (namespace, core), so a fleet of them always shares
    # its namespace and several groups may share it as long as their cores
    # differ.
    for label, values in (
        ("cores[].id", [c.id for c in testbed.cores]),
        ("cores[].namespace", [c.namespace for c in testbed.cores]),
        ("gnbs[].id", [g.id for g in testbed.gnbs]),
        (
            "gnbs[].namespace",
            [g.namespace for g in testbed.gnbs if not g.simulated],
        ),
    ):
        seen: set[str] = set()
        for value in values:
            if value in seen:
                errors.append(f"{label}: duplicate value {value!r}")
            seen.add(value)

    # A gNB namespace must not collide with the transport/RIC namespaces: those
    # are singletons and mistyping one would silently deploy into the wrong place.
    singleton_ns = {"ricplt", "ricxapp", "argo"}
    if testbed.transport.enabled:
        singleton_ns.add(testbed.transport.namespace)
    for gnb in testbed.gnbs:
        if gnb.namespace in singleton_ns:
            errors.append(
                f"gnbs[].namespace: {gnb.namespace!r} is reserved for a singleton "
                f"component ({', '.join(sorted(singleton_ns))})"
            )
    for core in testbed.cores:
        if core.namespace in singleton_ns:
            errors.append(
                f"cores[].namespace: {core.namespace!r} is reserved for a singleton "
                f"component ({', '.join(sorted(singleton_ns))})"
            )

    # -- gNB -> core links ------------------------------------------------ //
    core_ids = {c.id for c in testbed.cores}
    for index, gnb in enumerate(testbed.gnbs):
        if gnb.core not in core_ids:
            errors.append(
                f"gnbs[{index}].core: {gnb.core!r} does not match any cores[].id "
                f"(declared: {', '.join(sorted(core_ids))})"
            )

    # A core may serve several radios, but they must agree on the identity the
    # core advertises (AMF plmnList / NSSF nsiList have a single entry).
    by_core: dict[str, list[Gnb]] = {}
    for gnb in testbed.gnbs:
        by_core.setdefault(gnb.core, []).append(gnb)
    for core_id, gnb_group in by_core.items():
        first = gnb_group[0]
        for other in gnb_group[1:]:
            if other.radio.plmn.digits != first.radio.plmn.digits:
                errors.append(
                    f"gnbs[].core: {first.id!r} and {other.id!r} both serve "
                    f"{core_id!r} but declare different PLMNs "
                    f"({first.radio.plmn.digits} vs {other.radio.plmn.digits})"
                )
            if other.radio.tac != first.radio.tac:
                errors.append(
                    f"gnbs[].core: {first.id!r} and {other.id!r} both serve "
                    f"{core_id!r} but declare different TACs "
                    f"({first.radio.tac} vs {other.radio.tac})"
                )

    # -- transport consistency -------------------------------------------- //
    # A plane can only enter the fabric if the core half it talks to is there:
    # the AMF returns N2 through its access route, so an AMF that was told to
    # stay direct cannot answer a radio that routed N2 through the emulated
    # network (it would have no gateway to send the reply to).  The reverse is
    # fine -- a direct radio reaches a fabric-attached AMF over the shared
    # subnet -- so only this direction is refused.
    cores_by_id = {c.id: c for c in testbed.cores}
    for gnb in testbed.gnbs:
        core = cores_by_id.get(gnb.core)
        if core is None:
            continue  # already reported as an unknown core
        for plane, attach, half, core_attach in (
            ("n2", gnb.attach_n2, "AMF", core.amf_attach),
            ("n3", gnb.attach_n3, "UPF", core.upf_attach),
        ):
            if attach is not None and core_attach is None:
                errors.append(
                    f"gnbs[{gnb.id}].attach.{plane}: {attach!r} sends this plane "
                    f"through the emulated fabric, but core {core.id!r} declares "
                    f"its {half} as {ATTACH_DIRECT!r}. Attach the {half} too "
                    f"(cores[].attach) or set this plane to {ATTACH_DIRECT!r}."
                )

    if not testbed.transport.enabled:
        # One flag turns the emulated network off without touching the
        # attachment plan, so every plane is direct and the switches in the file
        # are inert.  Said once, not per entry.
        warnings.append(
            "transport.enabled is false: every `attach` point is ignored and all "
            "gNB/core planes connect directly"
        )

    uses_fabric = any(c.via_transport for c in testbed.cores) or any(
        gnb.attach_n2 or gnb.attach_n3 for gnb in testbed.gnbs
    )
    if testbed.transport.enabled and not uses_fabric:
        warnings.append(
            "transport.enabled is true but no core half or gNB attaches to it, "
            "so the transport network is NOT deployed: attach at least one "
            "plane, or set transport.enabled: false"
        )
    unused_cores = core_ids - set(by_core)
    for core_id in sorted(unused_cores):
        warnings.append(f"core {core_id!r} has no gNB attached to it")

    # -- simulated gNBs: one release per (namespace, core) ------------------ //
    # The UERANSIM chart takes the AMF address, the node and the macvlan parent
    # NIC as release-wide values, so everything it deploys must agree on them.
    # Grouping is (namespace, core) -- two groups that share both are one
    # release, and a difference the chart cannot express is refused here.
    releases: dict[tuple[str, str], list[Gnb]] = {}
    for gnb in testbed.gnbs:
        if gnb.simulated:
            releases.setdefault((gnb.namespace, gnb.core), []).append(gnb)
    for (namespace, core_id), fleet in releases.items():
        where = f"simulated gNBs of {namespace}/{core_id}"
        first = fleet[0]
        for other in fleet[1:]:
            if other.node != first.node:
                errors.append(
                    f"{where}: {first.id!r} runs on {first.node!r} and "
                    f"{other.id!r} on {other.node!r}, but they are one Helm "
                    f"release and the chart takes `network.master` and the node "
                    f"selector once. Put them on one node, or in namespaces of "
                    f"their own."
                )
            if other.traffic != first.traffic:
                errors.append(
                    f"{where}: {first.id!r} and {other.id!r} carry different "
                    f"`traffic` settings, but they are one Helm release"
                )
    # A core attached to the fabric whose radios all bypass it has an idle host
    # and an idle route: worth saying once, per plane.
    for core in testbed.cores:
        radios = by_core.get(core.id, [])
        if not radios:
            continue
        if core.amf_attach is not None and not any(g.attach_n2 for g in radios):
            warnings.append(
                f"core {core.id!r}: the AMF attaches to {core.amf_attach} but no "
                f"gNB sends N2 through the fabric; that path is unused "
                f"(`attach: direct` would drop it)"
            )
        if core.upf_attach is not None and not any(g.attach_n3 for g in radios):
            warnings.append(
                f"core {core.id!r}: the UPF attaches to {core.upf_attach} but no "
                f"gNB sends N3 through the fabric; that path is unused "
                f"(`attach: direct` would drop it)"
            )

    # -- where the user plane runs ------------------------------------------ //
    # With the transport network the UPF's N3 is routed: the gNB hands packets
    # to the Mininet gateway of its access subnet, which forwards them to the
    # UPF wherever it is.  In DIRECT mode there is no router at all -- the gNB
    # NAD sits on the core's own /22 and reaches the UPF over the node NICs, so
    # a UPF on a different node only works if the underlay is one flat L2
    # domain.  That is a property of the site, not of this tool, so it is
    # reported rather than refused.
    for core in testbed.cores:
        radios = [g for g in testbed.gnbs if g.core == core.id]
        if not radios or core.upf_node is None:
            continue
        routed = testbed.transport.enabled and core.upf_attach is not None
        if routed:
            continue
        gnb_nodes = {g.node for g in radios}
        if core.upf_node not in gnb_nodes:
            warnings.append(
                f"core {core.id!r} is in direct mode but its UPF runs on "
                f"{core.upf_node!r} while its radio(s) run on "
                f"{', '.join(sorted(gnb_nodes))}: N3 has no router in direct "
                f"mode, so this only works if those nodes share one L2 domain. "
                f"Co-locate them with `upf_node`, or enable the transport network."
            )

    # -- optional RAN emulator --------------------------------------------- //
    if testbed.nori.enabled:
        if not testbed.nori.node:
            errors.append(
                "nori.node: required when nori.enabled is true (the simulator is "
                "CPU bound, so it is pinned to a named node)"
            )
        elif testbed.nori.node not in testbed.nodes:
            errors.append(
                f"nori.node: {testbed.nori.node!r} is not declared under `nodes:`"
            )
        if testbed.nori.namespace in singleton_ns:
            errors.append(
                f"nori.namespace: {testbed.nori.namespace!r} is reserved for a "
                f"singleton component ({', '.join(sorted(singleton_ns))})"
            )

    # -- reconcile cadence ------------------------------------------------- //
    # `argo.schedule` is the tick; the WorkflowTemplate caps ONE run at
    # activeDeadlineSeconds.  If the tick is shorter than a run, the ceiling can
    # never be reached: with concurrencyPolicy: Forbid the run that is still
    # going simply makes the next tick be skipped, so the loop degrades to
    # "one sample per completed run" while looking 2x faster on paper.  This is
    # the mistake the template comments warn about; catching it at parse time
    # costs nothing.
    if testbed.argo_enabled and testbed.argo_cron:
        interval = cron_interval_seconds(testbed.argo_schedule)
        deadline = testbed.argo_deadline_seconds
        if interval is not None and interval <= deadline:
            warnings.append(
                f"argo.schedule {testbed.argo_schedule!r} fires every {interval}s, "
                f"but one run may take up to {deadline}s: the next tick would be "
                f"skipped whenever a gate waits (concurrencyPolicy: Forbid). Use a "
                f"tick of at least {deadline + ARGO_TICK_MARGIN_SECONDS}s or lower "
                f"argo.deadline_seconds."
            )
        elif interval is not None and interval <= deadline + ARGO_TICK_MARGIN_SECONDS:
            warnings.append(
                f"argo.deadline_seconds={deadline} leaves only "
                f"{interval - deadline}s before the next tick "
                f"({testbed.argo_schedule!r}); a run that finishes just in time "
                f"still delays the sample after it."
            )

    if errors:
        raise ConfigError(
            "invalid testbed description"
            + (f" ({testbed.source})" if testbed.source else "")
            + ":\n  - "
            + "\n  - ".join(errors)
        )
    return warnings


def _parse_xapps(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("xapps: expected a list such as [kpm, ccc]")
    out: list[str] = []
    for index, item in enumerate(raw):
        name = _as_str(item, f"xapps[{index}]")
        if name not in SUPPORTED_XAPPS:
            raise ConfigError(
                f"xapps[{index}]: unsupported xApp {name!r}. "
                f"Supported: {', '.join(SUPPORTED_XAPPS)}."
            )
        if name in out:
            raise ConfigError(f"xapps[{index}]: {name!r} listed twice")
        out.append(name)
    # CCC consumes KPM metrics (dynamic mode), so it must come after KPM.
    if "ccc" in out and "kpm" in out and out.index("ccc") < out.index("kpm"):
        out.remove("kpm")
        out.insert(out.index("ccc"), "kpm")
    return tuple(out)


def _parse_rapps(raw: Any) -> tuple[str, ...]:
    """rApps to package and deploy through the Non-RT RIC rAppManager.

    Order is kept as written: an rApp is deployed after every xApp (its A1
    policies need a consumer), but among themselves they have no dependency, and
    a future one that does will want its own order.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("rapps: expected a list such as [slicing]")
    out: list[str] = []
    for index, item in enumerate(raw):
        name = _as_str(item, f"rapps[{index}]")
        if name not in SUPPORTED_RAPPS:
            raise ConfigError(
                f"rapps[{index}]: unsupported rApp {name!r}. "
                f"Supported: {', '.join(SUPPORTED_RAPPS)}."
            )
        if name in out:
            raise ConfigError(f"rapps[{index}]: {name!r} listed twice")
        out.append(name)
    return tuple(out)


def _parse_argo(raw: Any) -> tuple[bool, bool, str, int]:
    if raw is None:
        return True, False, DEFAULT_ARGO_SCHEDULE, ARGO_RUN_CEILING_SECONDS
    data = _require_mapping(raw, "argo")
    _reject_unknown(data, {"enabled", "cron", "schedule", "deadline_seconds"}, "argo")
    deadline = data.get("deadline_seconds", ARGO_RUN_CEILING_SECONDS)
    if isinstance(deadline, bool) or not isinstance(deadline, int):
        raise ConfigError(
            f"argo.deadline_seconds: expected a whole number of seconds, got {deadline!r}"
        )
    if deadline < 60:
        raise ConfigError(
            f"argo.deadline_seconds: {deadline} is too short to run a single gate; "
            f"use at least 60"
        )
    return (
        _as_bool(data.get("enabled", True), "argo.enabled"),
        _as_bool(data.get("cron", False), "argo.cron"),
        _as_cron(data.get("schedule", DEFAULT_ARGO_SCHEDULE), "argo.schedule"),
        deadline,
    )


DEFAULT_NORI_NAMESPACE = "ran"

#: Where the ns-3 build lives inside the image, and the scenario that build was
#: made for.  Used ONLY to build the default invocation below: once
#: `nori.command` / `nori.args` are in the file, those are used verbatim.
NORI_WORKDIR = "/home/developer/ns-3-dev"
NORI_DEFAULT_SCENARIO = "nori-testbed-scenario"

#: The invocation the hand-maintained manifest had, minus the E2 flags (which
#: the renderer appends).  Kept here as data so `runner plan` can show it.
DEFAULT_NORI_COMMAND: tuple[str, ...] = ("/bin/bash",)
DEFAULT_NORI_ARGS: tuple[str, ...] = (
    "-c",
    f"cd {NORI_WORKDIR} && ./ns3 run {NORI_DEFAULT_SCENARIO} -- --simTime=0",
)

#: Flags the renderer appends and the config must not repeat: their values are
#: the resolved RIC endpoint, so a literal here would be stale after the next
#: RIC re-install -- silently, because the pod would still start.
NORI_RESERVED_FLAGS = ("--ipE2TermRic", "--ipE2TermRicPort")


def _as_str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{where}: expected a non-empty list of strings")
    out: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item:
            raise ConfigError(
                f"{where}[{index}]: expected a non-empty string, got {item!r}"
            )
        out.append(item)
    return tuple(out)


def _parse_nori(raw: Any) -> Nori:
    data = _require_mapping(raw if raw is not None else {"enabled": False}, "nori")
    _reject_unknown(
        data,
        {"enabled", "namespace", "node", "command", "args"},
        "nori",
    )
    enabled = _as_bool(data.get("enabled", False), "nori.enabled")
    namespace = data.get("namespace")
    node = data.get("node")
    command = (
        _as_str_list(data["command"], "nori.command")
        if "command" in data
        else DEFAULT_NORI_COMMAND
    )
    args = (
        _as_str_list(data["args"], "nori.args")
        if "args" in data
        else DEFAULT_NORI_ARGS
    )
    # The E2 endpoint is resolved from the RIC Service at render time; a literal
    # in `args` would survive an apply and then point at a dead ClusterIP.
    # Scanned per whitespace-separated token, because the shell form carries the
    # whole invocation in ONE argument.
    for arg in args:
        for token in arg.split():
            for flag in NORI_RESERVED_FLAGS:
                if token == flag or token.startswith(f"{flag}="):
                    raise ConfigError(
                        f"nori.args: {flag} is not configurable -- it is appended "
                        f"from the RIC Service ClusterIP at render time. Remove it "
                        f"from `args`."
                    )
    return Nori(
        enabled=enabled,
        namespace=(
            _as_str(namespace, "nori.namespace") if namespace else DEFAULT_NORI_NAMESPACE
        ),
        node=_as_str(node, "nori.node") if node else None,
        command=command,
        args=args,
    )


# --------------------------------------------------------------------------- //
# Entry points
# --------------------------------------------------------------------------- //

TOP_LEVEL_KEYS = {
    "cluster",
    "nodes",
    "transport",
    "cores",
    "gnbs",
    "xapps",
    "rapps",
    "nori",
    "argo",
}


def parse(raw: Mapping[str, Any], source: Path | None = None) -> Testbed:
    """Build a :class:`Testbed` from an already-loaded mapping."""
    data = _require_mapping(raw, "testbed")
    # Retired on purpose, and refused rather than ignored: O1 is not a switch
    # any more.  It is always on (every OCUDU function is registered), and its
    # endpoint is derived from the SMO that `infra` installs, like the RIC's.
    if "o1" in data:
        raise ConfigError(
            "o1: no longer configurable — O1 is always on and its endpoint is "
            "derived from the SMO `infra` installs (the onap/sdnc Service). "
            "Remove the `o1:` section; `runner o1 status` inspects the "
            "registration."
        )
    if "ocudu" in data:
        raise ConfigError(
            "ocudu: no longer a top-level section — put the OCUDU build "
            "settings under each `kind: ocudu` gNB as `gnbs[].ocudu`"
        )
    _reject_unknown(data, TOP_LEVEL_KEYS, "testbed")

    cluster = _parse_cluster(_require(data, "cluster", "testbed"))
    nodes = _parse_nodes(_require(data, "nodes", "testbed"))
    transport = _parse_transport(data.get("transport") or {"enabled": False})
    cores = _parse_cores(data.get("cores"), transport)
    gnbs = _parse_gnbs(data.get("gnbs"), nodes, transport)
    nori = _parse_nori(data.get("nori"))
    xapps = _parse_xapps(data.get("xapps"))
    rapps = _parse_rapps(data.get("rapps"))
    argo_enabled, argo_cron, argo_schedule, argo_deadline = _parse_argo(data.get("argo"))

    testbed = Testbed(
        cluster=cluster,
        nodes=nodes,
        transport=transport,
        cores=cores,
        gnbs=gnbs,
        nori=nori,
        xapps=xapps,
        rapps=rapps,
        argo_enabled=argo_enabled,
        argo_cron=argo_cron,
        argo_schedule=argo_schedule,
        argo_deadline_seconds=argo_deadline,
        source=source,
    )
    warnings = _validate(testbed)
    # `replace`, not a second `Testbed(...)`: this used to re-list every field by
    # hand, so a NEW field was silently reset to its default here and the file
    # said something the runner did not act on.
    return replace(testbed, warnings=tuple(warnings))


def load(path: str | Path) -> Testbed:
    """Load and validate a ``testbed.yaml``."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"{path}: not found. Copy testbed.example.yaml to {path.name} and "
            f"fill in your cluster's details."
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:  # pragma: no cover - exercised by hand
        raise ConfigError(f"{path}: not valid YAML: {exc}") from exc
    if raw is None:
        raise ConfigError(f"{path}: file is empty")
    return parse(raw, source=path)
