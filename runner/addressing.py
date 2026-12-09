"""Derive the whole internal address plan from the testbed description.

Nothing in here is user configurable.  The plan is a pure function of the
*ordinal* of each gNB/core pair (its position in ``gnbs:``), which makes the
result stable, reproducible and provably disjoint:

* pair 1 reproduces the reference deployment byte for byte,
* pair *n* gets blocks that cannot collide with any earlier pair.

The namespace layout is one namespace per instance (``core``/``ran`` for the
first pair, free-form afterwards), so NAD *names* never change -- only the
namespace and the addresses do.

Address map (per pair ordinal ``i``, 1-based)
--------------------------------------------

``172.21.0.0/16`` is the N2/N3 space.  Each pair consumes two /22 blocks,
allocated sequentially from ``172.21.4.0/22``:

===============  =========================  =================================
block            role                       addresses
===============  =========================  =================================
N2 block         AMF <-> gNB                ``172.21.<b+2>.94``   AMF NAD
                                            ``172.21.<b+2>.96``   gNB NAD (direct)
                                            ``172.21.<b+2>.200``  Mininet gateway
N3 block         UPF <-> gNB                ``172.21.<b>.95``     UPF NAD
                                            ``172.21.<b>.96``     gNB NAD (direct)
                                            ``172.21.<b>.200``    Mininet gateway
===============  =========================  =================================

One UPF per core means a single N3 path, so a pair is always exactly two
blocks: pair 1 takes ``172.21.4.0/22`` + ``172.21.8.0/22``, pair 2 takes
``172.21.12.0/22`` + ``172.21.16.0/22``, and so on.

The emulated-access side (only used when the transport network is enabled) is
``10.0.<2i>.0/24`` for N2 and ``10.0.<2i+1>.0/24`` for N3: the gNB takes
``.92`` and the Mininet pod terminates the path on ``.254``.

Inside the emulated fabric each pair is isolated by its own VLAN (``10``,
``30``, ...) and its own ``192.168.<i>.0/24`` link block, so the paths are
independent even though all pairs ride the same Mininet pod.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass

from . import fabric
from .config import Core, Gnb, GnbKind, Pair, Testbed
from .errors import ConfigError

#: First /22 handed out.  172.21.4.0/22 is the reference deployment's N2 block.
FIRST_BLOCK_OCTET = 4
#: /22 blocks are 4 apart in the third octet.
BLOCK_STEP = 4
PREFIX = 22

#: Host offsets inside a block, shared by every pair.
AMF_HOST = 94
UPF_HOST = 95
GNB_DIRECT_HOST = 96
MININET_HOST = 200

#: Emulated-access side.
GNB_ACCESS_HOST = 92
MININET_GW_HOST = 254

#: First MSIN handed to a core's simulated UEs.  One 100 000-wide block per core
#: (core 1: 100000-199999, core 2: 200000-299999, ...).  The block is far above
#: the MSINs the core chart provisions by hand (100-116) and above its 360-UE
#: default range (200-559), so a simulated fleet can never collide with a
#: subscriber somebody already wrote down.
SIM_IMSI_MSIN_BASE = 100_000

#: NodePort bands.  Base + 10 per pair keeps a handful of pairs clear of the
#: singleton services below.
WEBUI_NODEPORT_BASE = 30002
NETCONF_NODEPORT_BASE = 30831
NODEPORT_STRIDE = 10

#: NodePorts owned by singleton components (ONOS, Mininet API, InfluxDB,
#: Grafana, Argo UI, registry).  The allocation must never land on one.
RESERVED_NODEPORTS = {
    30083,  # ONOS netconf
    30101,  # ONOS karaf
    30123,  # Mininet API
    30181,  # ONOS REST
    30505,  # ONOS debug
    31000,  # Grafana
    31653,  # ONOS OpenFlow
    32000,  # local registry
    32086,  # InfluxDB
    32746,  # Argo UI
}


@dataclass(frozen=True)
class CorePlan:
    """Addresses and ports owned by **one core**.

    A core is deployed once, no matter how many radios point at it, so its N2/N3
    blocks, UE pools and webui port are allocated per core.  Two gNBs attached to
    the same core therefore share the AMF/UPF addresses instead of each getting
    their own pair of blocks.
    """

    ordinal: int
    core: Core

    n2_block: str
    n3_block: str
    amf_n2_ip: str
    upf_n3_ip: str
    mininet_n2_gw_ip: str
    mininet_n3_gw_ip: str

    ue_pool_data: str
    ue_pool_ims: str
    webui_nodeport: int

    #: How many gNBs point at this core, and the fleet totals.  Needed so that
    #: topology node ids are unique and stable without a shared counter.
    gnb_count: int
    total_gnbs: int
    total_cores: int

    #: First IMSI and size of the simulated UE block this core serves, or
    #: ``(None, 0)`` when it serves no simulated UEs.  One contiguous block per
    #: core, because the subscriber Job provisions exactly one range.
    sim_ue_start_imsi: str | None = None
    sim_ue_count: int = 0

    #: PINNED ClusterIPs of the core's N2/N3 rendezvous Services.  Only set when
    #: the core declares them; a gNB with ``n2n3: pod-net`` requires them, and
    #: they are what the gNB dials instead of an address on the core's L2.
    amf_n2_service_ip: str | None = None
    upf_n3_service_ip: str | None = None

    @property
    def amf_switch(self) -> str | None:
        """Switch the AMF's N2 host attaches to, or ``None`` for direct."""
        return self.core.amf_attach

    @property
    def upf_switch(self) -> str | None:
        """Switch the UPF's N3 host attaches to, or ``None`` for direct."""
        return self.core.upf_attach

    @property
    def amf_via_transport(self) -> bool:
        return self.core.amf_via_transport

    @property
    def upf_via_transport(self) -> bool:
        return self.core.upf_via_transport

    # Interface names on the Mininet pod.  First core keeps the historical names.
    @property
    def suffix(self) -> str:
        return "" if self.ordinal == 1 else f"-{self.ordinal}"

    @property
    def mn_if_n2_amf(self) -> str:
        return f"n2-amf{self.suffix}"

    @property
    def mn_if_n3_upf(self) -> str:
        return f"n3-upf{self.suffix}"

    # gNB hosts are numbered first, then one AMF and one UPF host per core, so a
    # single core with a single radio keeps h1/h2/h3.
    @property
    def node_amf(self) -> str:
        return f"h{self.total_gnbs + self.ordinal}"

    @property
    def node_upf(self) -> str:
        return f"h{self.total_gnbs + self.total_cores + self.ordinal}"


@dataclass(frozen=True)
class PairPlan:
    """One gNB and the addressing it uses to reach its core.

    Core-scoped values are delegated to :attr:`core_plan` so call sites can keep
    reading ``pair.amf_n2_ip`` while the allocation stays per core.
    """

    ordinal: int
    pair: Pair
    core_plan: CorePlan
    #: 1-based position of this gNB among the radios attached to the same core.
    index_in_core: int

    # Addresses of *this* gNB inside its core's blocks (direct mode).  ``None``
    # when the gNB reaches the core over the pod network (`n2n3: pod-net`): that
    # mode takes no address from the core's blocks at all.
    gnb_direct_n2_ip: str | None
    gnb_direct_n3_ip: str | None

    # Emulated-access side (gNB <-> Mininet pod).
    n2_access_net: str
    n3_access_net: str
    gnb_access_n2_ip: str
    gnb_access_n3_ip: str
    gnb_access_n2_gw: str
    gnb_access_n3_gw: str

    # Inside the emulated fabric.
    link_net: str
    gnb_amf_link_ip: str
    amf_gnb_link_ip: str
    gnb_upf_link_ip: str
    upf_gnb_link_ip: str
    vlan_n3: int

    #: NodePort of the O1 NETCONF server, or ``None`` for a gNB that has none
    #: (a simulated gNB).  Allocated only where it is used, so a fleet of
    #: simulators does not consume the NodePort band.
    netconf_nodeport: int | None

    #: Simulated UEs of this gNB: first IMSI and count, or ``(None, 0)``.
    ue_start_imsi: str | None = None
    ue_count: int = 0
    ue_pod_size: int = 0

    # -- core-scoped values, delegated ----------------------------------- //
    @property
    def n2_block(self) -> str:
        return self.core_plan.n2_block

    @property
    def n3_block(self) -> str:
        return self.core_plan.n3_block

    @property
    def uses_pod_network(self) -> bool:
        """True when this gNB reaches the core over the pod network.

        Such a gNB takes NO address from the core's blocks, so the plan holds
        none for it and the renderer emits no N2/N3 NAD: the core is reached
        through a pinned ClusterIP instead (see ``amf_target``).
        """
        return str(getattr(self.pair.gnb.n2n3, "value", self.pair.gnb.n2n3)) == "pod-net"

    @property
    def amf_target(self) -> str:
        """The address this gNB's N2 (NGAP) socket dials -- bare, no prefix."""
        if self.uses_pod_network:
            return self.core_plan.amf_n2_service_ip or ""
        return _addr_only(self.amf_n2_ip)

    @property
    def upf_target(self) -> str:
        """The address this gNB's N3 (GTP-U) socket dials -- bare, no prefix."""
        if self.uses_pod_network:
            return self.core_plan.upf_n3_service_ip or ""
        return _addr_only(self.upf_n3_ip)

    @property
    def needs_core_nad(self) -> bool:
        return not self.uses_pod_network

    @property
    def amf_n2_ip(self) -> str:
        return self.core_plan.amf_n2_ip

    @property
    def upf_n3_ip(self) -> str:
        return self.core_plan.upf_n3_ip

    @property
    def mininet_n2_gw_ip(self) -> str:
        return self.core_plan.mininet_n2_gw_ip

    @property
    def mininet_n3_gw_ip(self) -> str:
        return self.core_plan.mininet_n3_gw_ip

    @property
    def ue_pool_data(self) -> str:
        return self.core_plan.ue_pool_data

    @property
    def ue_pool_ims(self) -> str:
        return self.core_plan.ue_pool_ims

    @property
    def webui_nodeport(self) -> int:
        return self.core_plan.webui_nodeport

    # -- names ----------------------------------------------------------- //
    @property
    def suffix(self) -> str:
        return "" if self.ordinal == 1 else f"-{self.ordinal}"

    @property
    def mn_if_n2_amf(self) -> str:
        return self.core_plan.mn_if_n2_amf

    @property
    def mn_if_n3_upf(self) -> str:
        return self.core_plan.mn_if_n3_upf

    @property
    def mn_if_n2_gnb(self) -> str:
        return f"n2-gnb{self.suffix}"

    @property
    def mn_if_n3_gnb(self) -> str:
        return f"n3-gnb{self.suffix}"

    @property
    def node_gnb(self) -> str:
        return f"h{self.ordinal}"

    @property
    def node_amf(self) -> str:
        return self.core_plan.node_amf

    @property
    def node_upf(self) -> str:
        return self.core_plan.node_upf

    # -- where each plane enters the emulated fabric ---------------------- //
    @property
    def n2_switch(self) -> str | None:
        """Switch the N2 path enters the fabric on, or ``None`` for direct."""
        return self.pair.gnb.attach_n2

    @property
    def n3_switch(self) -> str | None:
        """Switch the N3 path enters the fabric on, or ``None`` for direct."""
        return self.pair.gnb.attach_n3

    @property
    def uses_transport_n2(self) -> bool:
        return self.n2_switch is not None

    @property
    def uses_transport_n3(self) -> bool:
        return self.n3_switch is not None

    @property
    def uses_transport(self) -> bool:
        return self.uses_transport_n2 or self.uses_transport_n3

    # -- per-plane addresses the NADs carry ------------------------------- //
    # Written once here so the gNB renderer cannot pick the fabric address for a
    # direct plane (or the reverse) in one template and the other in another.
    @property
    def gnb_n2_ip(self) -> str:
        if self.uses_transport_n2:
            return self.gnb_access_n2_ip
        return self.gnb_direct_n2_ip or ""

    @property
    def gnb_n3_ip(self) -> str:
        if self.uses_transport_n3:
            return self.gnb_access_n3_ip
        return self.gnb_direct_n3_ip or ""

    @property
    def sim_ues(self) -> int:
        return self.ue_count


@dataclass(frozen=True)
class AddressPlan:
    """The complete plan for a testbed."""

    testbed: Testbed
    cores: tuple[CorePlan, ...]
    pairs: tuple[PairPlan, ...]

    def for_gnb(self, gnb_id: str) -> PairPlan:
        for plan in self.pairs:
            if plan.pair.gnb.id == gnb_id:
                return plan
        raise KeyError(gnb_id)  # pragma: no cover - guarded by config validation

    def core(self, core_id: str) -> CorePlan:
        for plan in self.cores:
            if plan.core.id == core_id:
                return plan
        raise KeyError(core_id)  # pragma: no cover - guarded by config validation

    def pairs_for_core(self, core_id: str) -> tuple[PairPlan, ...]:
        return tuple(p for p in self.pairs if p.core_plan.core.id == core_id)

    @property
    def uses_transport(self) -> bool:
        return self.testbed.transport.enabled and any(p.uses_transport for p in self.pairs)


def _block_net(octet: int) -> str:
    return f"172.21.{octet}.0/{PREFIX}"


def _n2(octet: int, host: int) -> str:
    return f"172.21.{octet + 2}.{host}/{PREFIX}"


def _n3(octet: int, host: int) -> str:
    return f"172.21.{octet}.{host}/{PREFIX}"


def _uses_pod_network(gnb: Gnb) -> bool:
    """True when this gNB reaches the core over the pod network.

    Decided *before* an address is allocated: a `pod-net` gNB takes none from
    the core's blocks, so the plan must not reserve one for it either.
    """
    return str(getattr(gnb.n2n3, "value", gnb.n2n3)) == "pod-net"


def _addr_only(cidr: str) -> str:
    """Strip the prefix length: the gNB configs take a bare address."""
    return cidr.split("/", 1)[0]


def _imsi(plmn: str, core_ordinal: int, msin_offset: int) -> str:
    """IMSI of a simulated UE: the core's PLMN + a 10-digit MSIN.

    One 100 000-wide block per core, counted from :data:`SIM_IMSI_MSIN_BASE`, so
    the fleet of every core is contiguous and no two cores can overlap.  An
    IMSI is at most 15 digits, so a 6-digit PLMN (3-digit MNC) leaves 9 digits
    for the MSIN -- the block still fits, but a core count that would overflow
    is refused rather than wrapped.
    """
    width = 15 - len(plmn)
    msin = SIM_IMSI_MSIN_BASE * core_ordinal + msin_offset
    if msin >= 10**width:
        raise ConfigError(
            f"simulated UEs of core #{core_ordinal} would need MSIN {msin}, "
            f"which does not fit in {width} digit(s); use fewer cores or fewer "
            f"UEs per core"
        )
    return f"{plmn}{msin:0{width}d}"


#: Any IP network the allocator may compare against (IPv4 in practice).
_Net = ipaddress.IPv4Network | ipaddress.IPv6Network


def _access_nets(count: int, forbidden: tuple[_Net, ...]) -> list[_Net]:
    """The next ``count`` free ``10.x.y.0/24`` blocks for gNB access.

    The sequence starts at ``10.0.2.0/24`` -- the reference deployment's N2
    access subnet -- and walks up, skipping anything the chosen topology
    (``transport.topology``) already addresses: the same block may already host
    a gateway there, and reusing it would give two interfaces one address range.
    """
    out: list[_Net] = []
    second, third = 0, 2
    while len(out) < count:
        if third > 255:
            second += 1
            third = 0
            if second > 255:
                raise ConfigError(
                    "no free 10.x.y.0/24 block left for the gNB access subnets; "
                    "the chosen transport topology uses too much of 10.0.0.0/8"
                )
        candidate = ipaddress.ip_network(f"10.{second}.{third}.0/24")
        if not any(candidate.overlaps(net) for net in forbidden):
            out.append(candidate)
        third += 1
    return out


def build(testbed: Testbed) -> AddressPlan:
    """Allocate the full plan and assert it is internally consistent.

    Two passes, because the two multiplicities are independent:

    1. **cores** -- one N2/N3 block pair, one UE-pool pair and one webui port
       each, whether the core serves one radio or several;
    2. **gNBs** -- their own emulated-access subnets, fabric VLAN and link
       block, plus an address *inside their core's blocks* for direct mode.
    """
    gnb_counts: dict[str, int] = {}
    sim_ue_counts: dict[str, int] = {}
    core_plmn: dict[str, str] = {}
    for gnb in testbed.gnbs:
        gnb_counts[gnb.core] = gnb_counts.get(gnb.core, 0) + 1
        core_plmn.setdefault(gnb.core, gnb.radio.plmn.digits)
        if gnb.simulated and gnb.ues is not None:
            sim_ue_counts[gnb.core] = sim_ue_counts.get(gnb.core, 0) + gnb.ues.count

    cores: list[CorePlan] = []
    core_by_id: dict[str, CorePlan] = {}
    next_octet = FIRST_BLOCK_OCTET

    for ordinal, core in enumerate(testbed.cores, start=1):
        n2_octet = next_octet
        next_octet += BLOCK_STEP
        n3_octet = next_octet
        next_octet += BLOCK_STEP

        # The core's simulated UEs occupy one contiguous block, because the
        # subscriber Job provisions exactly one range.  The block is derived
        # from the core's ordinal, so it is stable across restarts and cannot
        # collide with another core's fleet.
        sim_count = sim_ue_counts.get(core.id, 0)
        sim_start = (
            _imsi(core_plmn[core.id], ordinal, 0) if sim_count else None
        )

        core_plan = CorePlan(
            ordinal=ordinal,
            core=core,
            n2_block=_block_net(n2_octet),
            n3_block=_block_net(n3_octet),
            amf_n2_ip=_n2(n2_octet, AMF_HOST),
            upf_n3_ip=_n3(n3_octet, UPF_HOST),
            mininet_n2_gw_ip=_n2(n2_octet, MININET_HOST),
            mininet_n3_gw_ip=_n3(n3_octet, MININET_HOST),
            amf_n2_service_ip=core.n2_service_ip,
            upf_n3_service_ip=core.n3_service_ip,
            ue_pool_data=f"10.{43 + 2 * ordinal}.0.0/16",
            ue_pool_ims=f"10.{44 + 2 * ordinal}.0.0/16",
            webui_nodeport=WEBUI_NODEPORT_BASE + NODEPORT_STRIDE * (ordinal - 1),
            gnb_count=gnb_counts.get(core.id, 0),
            total_gnbs=len(testbed.gnbs),
            total_cores=len(testbed.cores),
            sim_ue_start_imsi=sim_start,
            sim_ue_count=sim_count,
        )
        cores.append(core_plan)
        core_by_id[core.id] = core_plan

    pairs: list[PairPlan] = []
    per_core_index: dict[str, int] = {}
    # Simulated UEs are handed out per core, in gNB order, so the core's block
    # stays contiguous however the entries are interleaved in the file.
    sim_offset: dict[str, int] = {}

    # The emulated-access subnets are allocated in pair order, two per pair, and
    # never on top of an address the chosen topology already uses.
    topology = testbed.transport.topology
    forbidden = fabric.networks(fabric.load(topology)) if topology else ()
    access = _access_nets(2 * len(testbed.gnbs), forbidden)

    for ordinal, pair in enumerate(testbed.pairs(), start=1):
        core_plan = core_by_id[pair.core.id]
        index_in_core = per_core_index.get(pair.core.id, 0) + 1
        per_core_index[pair.core.id] = index_in_core
        n2_access = access[2 * (ordinal - 1)]
        n3_access = access[2 * (ordinal - 1) + 1]

        # Direct mode: the radio sits on the core's own subnets, so the host
        # offset has to differ from the AMF (.94) / UPF (.95) and from siblings.
        # The core may move the start (see Core.direct_host_start) when the
        # site's L2 already carries hosts inside these blocks.
        gnb_host = (
            pair.core.direct_host_start
            if pair.core.direct_host_start is not None
            else GNB_DIRECT_HOST
        ) + (index_in_core - 1)
        n2_octet = int(core_plan.n2_block.split(".")[2])
        n3_octet = int(core_plan.n3_block.split(".")[2])

        gnb = pair.gnb
        ue_count = gnb.ues.count if gnb.ues is not None else 0
        ue_start = None
        if ue_count:
            ue_start = _imsi(
                pair.gnb.radio.plmn.digits, core_plan.ordinal,
                sim_offset.get(pair.core.id, 0),
            )
            sim_offset[pair.core.id] = sim_offset.get(pair.core.id, 0) + ue_count

        pairs.append(
            PairPlan(
                ordinal=ordinal,
                pair=pair,
                core_plan=core_plan,
                index_in_core=index_in_core,
                gnb_direct_n2_ip=(
                    None if _uses_pod_network(gnb) else _n2(n2_octet, gnb_host)
                ),
                gnb_direct_n3_ip=(
                    None if _uses_pod_network(gnb) else _n3(n3_octet, gnb_host)
                ),
                n2_access_net=f"{n2_access}",
                n3_access_net=f"{n3_access}",
                gnb_access_n2_ip=f"{n2_access.network_address + GNB_ACCESS_HOST}/24",
                gnb_access_n3_ip=f"{n3_access.network_address + GNB_ACCESS_HOST}/24",
                gnb_access_n2_gw=f"{n2_access.network_address + MININET_GW_HOST}",
                gnb_access_n3_gw=f"{n3_access.network_address + MININET_GW_HOST}",
                link_net=f"192.168.{ordinal}.0/24",
                gnb_amf_link_ip=f"192.168.{ordinal}.1/30",
                amf_gnb_link_ip=f"192.168.{ordinal}.2/30",
                gnb_upf_link_ip=f"192.168.{ordinal}.5/30",
                upf_gnb_link_ip=f"192.168.{ordinal}.6/30",
                vlan_n3=10 + 20 * (ordinal - 1),
                # Only a gNB with an O1 NETCONF server needs a port, and only
                # that one is checked for uniqueness.  Allocating one for every
                # simulated gNB would burn the band for nothing.
                netconf_nodeport=(
                    NETCONF_NODEPORT_BASE + NODEPORT_STRIDE * (ordinal - 1)
                    if gnb.kind is not GnbKind.UERANSIM
                    else None
                ),
                ue_start_imsi=ue_start,
                ue_count=ue_count,
                ue_pod_size=gnb.ues.pod_size if gnb.ues is not None else 0,
            )
        )

    plan = AddressPlan(testbed=testbed, cores=tuple(cores), pairs=tuple(pairs))
    _assert_consistent(plan)
    return plan


def _static_addresses(plan: AddressPlan) -> list[tuple[str, str]]:
    """Every statically assigned address, labelled for error messages."""
    out: list[tuple[str, str]] = []
    # Core-scoped: listed once, because N radios share them by design.
    for c in plan.cores:
        label = f"core {c.core.id}"
        out += [
            (f"{label} AMF N2", c.amf_n2_ip),
            (f"{label} UPF N3", c.upf_n3_ip),
            (f"{label} mininet n2 gateway", c.mininet_n2_gw_ip),
            (f"{label} mininet n3 gateway", c.mininet_n3_gw_ip),
        ]
    for p in plan.pairs:
        label = f"gNB {p.pair.gnb.id}"
        if p.gnb_direct_n2_ip:
            out.append((f"{label} N2 (direct)", p.gnb_direct_n2_ip))
        if p.gnb_direct_n3_ip:
            out.append((f"{label} N3 (direct)", p.gnb_direct_n3_ip))
        out += [
            (f"{label} access N2", p.gnb_access_n2_ip),
            (f"{label} access N3", p.gnb_access_n3_ip),
            (f"{label} <->AMF link", p.gnb_amf_link_ip),
            (f"{label} AMF<-> link", p.amf_gnb_link_ip),
            (f"{label} <->UPF link", p.gnb_upf_link_ip),
            (f"{label} UPF<-> link", p.upf_gnb_link_ip),
        ]
    return out


def _assert_consistent(plan: AddressPlan) -> None:
    """Fail loudly on any collision.  Called before a single command runs."""
    errors: list[str] = []

    # 0a. A gNB that reaches the core over the pod network dials a pinned
    #     ClusterIP; without one there is nothing to dial, and the gNB would come
    #     up with an empty AMF address.
    for p in plan.pairs:
        if not p.uses_pod_network:
            continue
        if not p.core_plan.amf_n2_service_ip:
            errors.append(
                f"gNB {p.pair.gnb.id}: n2n3 is 'pod-net' but core "
                f"{p.core_plan.core.id} declares no n2_service_ip to dial"
            )
        if not p.core_plan.upf_n3_service_ip:
            errors.append(
                f"gNB {p.pair.gnb.id}: n2n3 is 'pod-net' but core "
                f"{p.core_plan.core.id} declares no n3_service_ip to dial"
            )

    # 0. A core that moves its direct-mode gNB host start must stay inside the
    #    block it allocates and clear of the offsets the core itself uses.
    for c in plan.cores:
        start = c.core.direct_host_start
        if start is None:
            continue
        radios = sum(1 for p in plan.pairs if p.pair.core.id == c.core.id)
        highest = start + max(radios, 1) - 1
        if start <= UPF_HOST:
            errors.append(
                f"core {c.core.id}: direct_host_start {start} must be greater "
                f"than the AMF ({AMF_HOST}) and UPF ({UPF_HOST}) host offsets, "
                f"or a gNB would take an address the core itself uses"
            )
        if highest >= MININET_HOST:
            errors.append(
                f"core {c.core.id}: direct_host_start {start} leaves only "
                f"{MININET_HOST - start} host address(es) before the transport "
                f"gateway offset ({MININET_HOST}); {radios} radio(s) need one each"
            )

    # 1. No two interfaces may share an address.  Two macvlans with the same IP
    #    on one NIC is an ARP conflict that presents as random packet loss, so
    #    it must be caught here and never at runtime.
    seen: dict[str, str] = {}
    for label, cidr in _static_addresses(plan):
        addr = cidr.split("/", 1)[0]
        if addr in seen:
            errors.append(
                f"address {addr} is assigned twice: {seen[addr]} and {label}"
            )
        else:
            seen[addr] = label

    # 2. Allocated networks must be disjoint (routes would blackhole otherwise).
    networks: list[tuple[str, _Net]] = []
    for c in plan.cores:
        networks += [
            (f"core {c.core.id} N2 block", ipaddress.ip_network(c.n2_block)),
            (f"core {c.core.id} N3 block", ipaddress.ip_network(c.n3_block)),
            (f"core {c.core.id} UE data pool", ipaddress.ip_network(c.ue_pool_data)),
            (f"core {c.core.id} UE IMS pool", ipaddress.ip_network(c.ue_pool_ims)),
        ]
    for p in plan.pairs:
        networks += [
            (f"gNB {p.pair.gnb.id} N2 access", ipaddress.ip_network(p.n2_access_net)),
            (f"gNB {p.pair.gnb.id} N3 access", ipaddress.ip_network(p.n3_access_net)),
            (f"gNB {p.pair.gnb.id} fabric links", ipaddress.ip_network(p.link_net)),
        ]
    for i, (label_a, net_a) in enumerate(networks):
        for label_b, net_b in networks[i + 1 :]:
            if net_a.overlaps(net_b):
                errors.append(f"{label_a} ({net_a}) overlaps {label_b} ({net_b})")

    # 3. NodePorts must be unique and must not shadow a singleton service.
    ports: dict[int, str] = {}
    declared: list[tuple[str, int]] = [
        (f"core {c.core.id} webui", c.webui_nodeport) for c in plan.cores
    ] + [
        (f"gNB {p.pair.gnb.id} netconf", p.netconf_nodeport)
        for p in plan.pairs
        if p.netconf_nodeport is not None
    ]
    for label, port in declared:
        if port in RESERVED_NODEPORTS:
            errors.append(
                f"{label} NodePort {port} collides with a reserved singleton port"
            )
        if port in ports:
            errors.append(
                f"NodePort {port} is claimed by both {ports[port]} and {label}"
            )
        ports[port] = label

    # 4. VLAN ids must be unique inside the one shared fabric.
    vlans: dict[int, str] = {}
    for p in plan.pairs:
        label = f"gNB {p.pair.gnb.id} N3 VLAN"
        if p.vlan_n3 in vlans:
            errors.append(f"VLAN {p.vlan_n3} used by both {vlans[p.vlan_n3]} and {label}")
        vlans[p.vlan_n3] = label

    if errors:
        raise ConfigError(
            "the derived address plan is inconsistent:\n  - " + "\n  - ".join(errors)
        )


def describe(plan: AddressPlan) -> list[list[str]]:
    """Rows for the ``plan`` command's address table."""
    rows: list[list[str]] = []
    for p in plan.pairs:
        # A `pod-net` gNB holds no address of its own: naming the rendezvous it
        # dials is the useful answer, an empty cell is not.
        gnb_n2 = (
            f"{p.amf_target} (pod-net)" if p.uses_pod_network else p.gnb_n2_ip
        )
        gnb_n3 = (
            f"{p.upf_target} (pod-net)" if p.uses_pod_network else p.gnb_n3_ip
        )
        rows += [
            [str(p.ordinal), "AMF N2", p.amf_n2_ip, p.pair.core.namespace],
            [str(p.ordinal), "UPF N3", p.upf_n3_ip, p.pair.core.namespace],
            [str(p.ordinal), "gNB N2", gnb_n2, p.pair.gnb.namespace],
            [str(p.ordinal), "gNB N3", gnb_n3, p.pair.gnb.namespace],
            [
                str(p.ordinal),
                "mininet N2 gw",
                p.mininet_n2_gw_ip,
                plan.testbed.transport.namespace,
            ],
            [
                str(p.ordinal),
                "mininet N3 gw",
                p.mininet_n3_gw_ip,
                plan.testbed.transport.namespace,
            ],
        ]
        rows += [
            [
                str(p.ordinal),
                "N2 attach",
                p.n2_switch or "direct",
                p.pair.gnb.namespace,
            ],
            [
                str(p.ordinal),
                "N3 attach",
                p.n3_switch or "direct",
                p.pair.gnb.namespace,
            ],
            [str(p.ordinal), "VLAN N3", str(p.vlan_n3), ""],
            [str(p.ordinal), "UE pool (data)", p.ue_pool_data, p.pair.core.namespace],
            [str(p.ordinal), "UE pool (ims)", p.ue_pool_ims, p.pair.core.namespace],
            [str(p.ordinal), "webui NodePort", str(p.webui_nodeport), ""],
        ]
        if p.netconf_nodeport is not None:
            rows.append(
                [str(p.ordinal), "netconf NodePort", str(p.netconf_nodeport), ""]
            )
        if p.ue_count:
            rows.append(
                [
                    str(p.ordinal),
                    "simulated UEs",
                    f"{p.ue_start_imsi} x{p.ue_count} ({p.ue_pod_size}/pod)",
                    p.pair.gnb.namespace,
                ]
            )
    return rows
