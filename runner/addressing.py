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

from .config import Pair, Testbed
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

    # Addresses of *this* gNB inside its core's blocks (direct mode).
    gnb_direct_n2_ip: str
    gnb_direct_n3_ip: str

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

    netconf_nodeport: int

    # -- core-scoped values, delegated ----------------------------------- //
    @property
    def n2_block(self) -> str:
        return self.core_plan.n2_block

    @property
    def n3_block(self) -> str:
        return self.core_plan.n3_block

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

    @property
    def uses_transport(self) -> bool:
        return self.pair.core.via_transport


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


def build(testbed: Testbed) -> AddressPlan:
    """Allocate the full plan and assert it is internally consistent.

    Two passes, because the two multiplicities are independent:

    1. **cores** -- one N2/N3 block pair, one UE-pool pair and one webui port
       each, whether the core serves one radio or several;
    2. **gNBs** -- their own emulated-access subnets, fabric VLAN and link
       block, plus an address *inside their core's blocks* for direct mode.
    """
    gnb_counts: dict[str, int] = {}
    for gnb in testbed.gnbs:
        gnb_counts[gnb.core] = gnb_counts.get(gnb.core, 0) + 1

    cores: list[CorePlan] = []
    core_by_id: dict[str, CorePlan] = {}
    next_octet = FIRST_BLOCK_OCTET

    for ordinal, core in enumerate(testbed.cores, start=1):
        n2_octet = next_octet
        next_octet += BLOCK_STEP
        n3_octet = next_octet
        next_octet += BLOCK_STEP

        core_plan = CorePlan(
            ordinal=ordinal,
            core=core,
            n2_block=_block_net(n2_octet),
            n3_block=_block_net(n3_octet),
            amf_n2_ip=_n2(n2_octet, AMF_HOST),
            upf_n3_ip=_n3(n3_octet, UPF_HOST),
            mininet_n2_gw_ip=_n2(n2_octet, MININET_HOST),
            mininet_n3_gw_ip=_n3(n3_octet, MININET_HOST),
            ue_pool_data=f"10.{43 + 2 * ordinal}.0.0/16",
            ue_pool_ims=f"10.{44 + 2 * ordinal}.0.0/16",
            webui_nodeport=WEBUI_NODEPORT_BASE + NODEPORT_STRIDE * (ordinal - 1),
            gnb_count=gnb_counts.get(core.id, 0),
            total_gnbs=len(testbed.gnbs),
            total_cores=len(testbed.cores),
        )
        cores.append(core_plan)
        core_by_id[core.id] = core_plan

    pairs: list[PairPlan] = []
    per_core_index: dict[str, int] = {}

    for ordinal, pair in enumerate(testbed.pairs(), start=1):
        core_plan = core_by_id[pair.core.id]
        index_in_core = per_core_index.get(pair.core.id, 0) + 1
        per_core_index[pair.core.id] = index_in_core

        # Direct mode: the radio sits on the core's own subnets, so the host
        # offset has to differ from the AMF (.94) / UPF (.95) and from siblings.
        gnb_host = GNB_DIRECT_HOST + (index_in_core - 1)
        n2_octet = int(core_plan.n2_block.split(".")[2])
        n3_octet = int(core_plan.n3_block.split(".")[2])

        pairs.append(
            PairPlan(
                ordinal=ordinal,
                pair=pair,
                core_plan=core_plan,
                index_in_core=index_in_core,
                gnb_direct_n2_ip=_n2(n2_octet, gnb_host),
                gnb_direct_n3_ip=_n3(n3_octet, gnb_host),
                n2_access_net=f"10.0.{2 * ordinal}.0/24",
                n3_access_net=f"10.0.{2 * ordinal + 1}.0/24",
                gnb_access_n2_ip=f"10.0.{2 * ordinal}.{GNB_ACCESS_HOST}/24",
                gnb_access_n3_ip=f"10.0.{2 * ordinal + 1}.{GNB_ACCESS_HOST}/24",
                gnb_access_n2_gw=f"10.0.{2 * ordinal}.{MININET_GW_HOST}",
                gnb_access_n3_gw=f"10.0.{2 * ordinal + 1}.{MININET_GW_HOST}",
                link_net=f"192.168.{ordinal}.0/24",
                gnb_amf_link_ip=f"192.168.{ordinal}.1/30",
                amf_gnb_link_ip=f"192.168.{ordinal}.2/30",
                gnb_upf_link_ip=f"192.168.{ordinal}.5/30",
                upf_gnb_link_ip=f"192.168.{ordinal}.6/30",
                vlan_n3=10 + 20 * (ordinal - 1),
                netconf_nodeport=NETCONF_NODEPORT_BASE
                + NODEPORT_STRIDE * (ordinal - 1),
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
        out += [
            (f"{label} N2 (direct)", p.gnb_direct_n2_ip),
            (f"{label} N3 (direct)", p.gnb_direct_n3_ip),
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
    networks: list[tuple[str, ipaddress.IPv4Network]] = []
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
    ] + [(f"gNB {p.pair.gnb.id} netconf", p.netconf_nodeport) for p in plan.pairs]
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
        rows += [
            [str(p.ordinal), "AMF N2", p.amf_n2_ip, p.pair.core.namespace],
            [str(p.ordinal), "UPF N3", p.upf_n3_ip, p.pair.core.namespace],
            [str(p.ordinal), "gNB N2", p.gnb_direct_n2_ip, p.pair.gnb.namespace],
            [str(p.ordinal), "gNB N3", p.gnb_direct_n3_ip, p.pair.gnb.namespace],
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
            [str(p.ordinal), "gNB access N2", p.gnb_access_n2_ip, ""],
            [str(p.ordinal), "gNB access N3", p.gnb_access_n3_ip, ""],
            [str(p.ordinal), "VLAN N3", str(p.vlan_n3), ""],
            [str(p.ordinal), "UE pool (data)", p.ue_pool_data, p.pair.core.namespace],
            [str(p.ordinal), "UE pool (ims)", p.ue_pool_ims, p.pair.core.namespace],
            [str(p.ordinal), "webui NodePort", str(p.webui_nodeport), ""],
            [str(p.ordinal), "netconf NodePort", str(p.netconf_nodeport), ""],
        ]
    return rows
