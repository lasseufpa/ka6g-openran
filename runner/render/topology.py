"""Generate the Mininet topology for the whole scenario.

``transport.topology`` is the fabric document; this module **extends** it with
the attachment points the scenario needs.  The file provides the switches, the
switch-to-switch links, the QoS profiles and any hosts it wants; the runner adds
one gateway host per gNB/core half that uses the emulated network.

Why generate instead of template: the Mininet engine attaches a topology host's
interface to a pod interface **by name** (``engine.py:setup_multus_intfs``), so
the host names, the interface names and the pod annotations
(``runner/render/mininet.py``) are one contract that must never drift.

Where each path enters the fabric
---------------------------------

Every gNB and every core half names the **switch** its traffic is injected on
(``attach`` in ``testbed.yaml``): N2 and N3 for a gNB, the AMF and the UPF for a
core.  A plane that says ``direct`` never enters the fabric at all -- no host,
no link, and the gNB sits on the core's own subnet instead -- so the same
document describes a fully emulated deployment, a fully direct one, or any mix.

Each attachment is a **gateway host**: the emulated node the pod talks to, with
one ``origin: multus`` interface per plane carrying the pod's default gateway,
and one link into the fabric on the switch the config names.  The host forwards
between the two, which is why the switch it is cabled to is the real "where does
this gNB enter the network" knob.

Path isolation between pairs
----------------------------

Every pair gets its own

* gateway hosts (gNB / AMF / UPF) and their attach ports on the shared switches,
* VLAN inside the fabric (10, 30, ...),
* ``192.168.<n>.0/24`` link block for the internal /30 point-to-point links.

The fabric itself (``s3``/``s4`` and the inter-switch links) is shared, so the
paths differ at the access edges but are **not** link-disjoint end to end.
"""

from __future__ import annotations

import copy
from typing import Any

from .. import fabric
from ..addressing import AddressPlan
from ..errors import RenderError

ONOS_PORT = 6653

#: Link profiles the generated attachment links use.  A topology document is
#: expected to define its own; these are added only when it does not, so a file
#: that names its profiles differently is left alone.
QOS_PROFILES: dict[str, dict[str, Any]] = {
    "fast_access": {"bw": 10000, "delay": "0ms", "loss": 0},
    "slow_access": {"bw": 10000, "delay": "0ms", "loss": 0},
    "n3_access": {"bw": 10000, "delay": "0ms", "loss": 0},
}

#: Host MAC codes.  Reusing these exact values keeps pair 1 byte-identical to
#: the reference file; the pair ordinal goes in an earlier octet, so a later
#: pair can never collide with an earlier one.
_MAC_CODES = {"gnb_a": 0x11, "gnb_b": 0x15, "amf": 0x22, "upf": 0x33}


def onos_fqdn(namespace: str) -> str:
    return f"onos-service.{namespace}.svc.cluster.local"


def fabric_mac(ordinal: int, role: str) -> str:
    code = _MAC_CODES[role]
    return f"00:00:00:{ordinal - 1:02x}:00:{code:02x}"


class _Ports:
    """Hand out unique switch ports, one numbering per node.

    Mininet rejects a topology that puts two links on one port, and switching
    two gNBs onto the same switch (or N2 and N3 onto one switch) makes that
    easy to do by accident -- so the numbers are allocated instead of computed
    from an ordinal.  The fabric's own ports are reserved first, which keeps the
    first pair on port 1 and later ones on 4, 5, ... exactly as before.
    """

    def __init__(self) -> None:
        self._used: dict[str, set[int]] = {}

    def reserve(self, node: str, port: int) -> None:
        self._used.setdefault(node, set()).add(port)

    def next(self, node: str) -> int:
        used = self._used.setdefault(node, set())
        port = 1
        while port in used:
            port += 1
        used.add(port)
        return port


class _LinkIds:
    """Unique, readable link ids.

    The historical spelling is kept (``link-h1-s2``) so the reference topology
    renders unchanged; a collision -- two planes of one host on one switch --
    gets a numeric suffix rather than a new naming scheme.
    """

    def __init__(self) -> None:
        self._seen: set[str] = set()

    def new(self, candidate: str) -> str:
        link_id = candidate
        suffix = 2
        while link_id in self._seen:
            link_id = f"{candidate}-{suffix}"
            suffix += 1
        self._seen.add(link_id)
        return link_id


def render_topology(plan: AddressPlan) -> dict[str, Any]:
    """Build the topology document for every path that uses the fabric."""
    if not plan.testbed.transport.enabled:
        raise ValueError("transport network is disabled: no topology to render")

    transport = plan.testbed.transport
    transport_ns = transport.namespace
    if transport.topology is None:  # pragma: no cover - guarded by validation
        raise RenderError(
            "transport.topology is required: the runner does not generate a "
            "fabric of its own"
        )

    # `transport.topology` is the fabric.  Its switches, links and QoS profiles
    # are kept as they are; the gateway hosts this runner needs are added to the
    # switches the config names.  What the file must not do is address a subnet
    # the generated gateways also use -- `addressing` already moved those out of
    # its way.
    document = copy.deepcopy(fabric.load(transport.topology))
    nodes: dict[str, Any] = document.setdefault("nodes", {})
    links: list[dict[str, Any]] = document.setdefault("links", [])
    slices: list[dict[str, Any]] = document.setdefault("slices", [])

    ports = _Ports()
    link_ids = _LinkIds()
    # Every port the topology already uses is taken.
    for link in links:
        ports.reserve(link.get("src", ""), int(link.get("src_port", 0)))
        ports.reserve(link.get("dst", ""), int(link.get("dst_port", 0)))
        link_ids.new(str(link.get("link_id", "")))

    # ------------------------------------------------------------------ #
    # One gateway host per gNB, with one interface per plane that uses the
    # emulated fabric.  A fully direct gNB produces no host at all.
    # ------------------------------------------------------------------ #
    for pair in plan.pairs:
        if not pair.uses_transport:
            continue

        gnb = pair.node_gnb
        interfaces: dict[str, Any] = {}
        gnb_routes: dict[str, Any] = {}
        gnb_vlans: list[dict[str, Any]] = []
        host_ips: list[str] = []
        host_macs: list[str] = []
        n3_link_id: str | None = None

        def _add_host_link(switch: str, profile: str) -> str:
            """Attach the host to ``switch``; return the id of the new link."""
            link_id = link_ids.new(f"link-{gnb}-{switch}")
            links.append(
                {
                    "link_id": link_id,
                    "src": gnb,
                    # One port per link, in plane order: N2 is the host's first
                    # interface, N3 the second (or the first, if N2 is direct).
                    "src_port": len(host_ips),
                    "dst": switch,
                    "dst_port": ports.next(switch),
                    "profile": profile,
                }
            )
            return link_id

        # ---- N2: pod -> gateway host -> fabric -> AMF host -------------- //
        if pair.n2_switch is not None:
            interfaces[pair.mn_if_n2_gnb] = {
                "ip": _host_cidr(pair.n2_access_net, 254),
                "origin": "multus",
            }
            host_ips.append(pair.gnb_amf_link_ip)
            host_macs.append(fabric_mac(pair.ordinal, "gnb_a"))
            _add_host_link(pair.n2_switch, "fast_access")
            gnb_routes["gnb-amf"] = {
                "dst": pair.n2_block,
                "via": _addr_only(pair.amf_gnb_link_ip),
                "dev": "",
            }

        # ---- N3: pod -> gateway host -> trunk+VLAN -> UPF host ---------- //
        if pair.n3_switch is not None:
            interfaces[pair.mn_if_n3_gnb] = {
                "ip": _host_cidr(pair.n3_access_net, 254),
                "origin": "multus",
            }
            parent_idx = len(host_ips)
            host_ips.append("")
            host_macs.append(fabric_mac(pair.ordinal, "gnb_b"))
            n3_link_id = _add_host_link(pair.n3_switch, "n3_access")
            # The VLAN settings live on the link the traffic actually crosses,
            # which is why the trunk is declared here and the route points at it
            # by `dev_ref` (the device name is only known after the build).
            n3_link = links[-1]
            n3_link["vlan_mode"] = "trunk"
            n3_link["vlan_trunks"] = [pair.vlan_n3]
            gnb_vlans.append(
                {
                    "vlan_id": pair.vlan_n3,
                    "parent_idx": parent_idx,
                    "ip": pair.gnb_upf_link_ip,
                }
            )
            gnb_routes["gnb-upf1"] = {
                "dst": pair.n3_block,
                "via": _addr_only(pair.upf_gnb_link_ip),
                "dev_ref": {"link_id": n3_link_id, "vlan": pair.vlan_n3},
            }

        host_document: dict[str, Any] = {
            "type": "host",
            "labels": {"nf_type": "gnb"},
            "ip": host_ips,
            "mac": host_macs,
            "interfaces": interfaces,
            "routes": gnb_routes,
        }
        if gnb_vlans:
            host_document["vlan_subinterfaces"] = gnb_vlans
        if gnb in nodes:
            raise RenderError(
                f"transport.topology: the packaged topology already defines a "
                f"node {gnb!r}, which is the gateway host this runner needs for "
                f"gNB {pair.pair.gnb.id}; rename that host or the gNB"
            )
        nodes[gnb] = host_document

        # ---- named slices (metadata for the SDN apps) ------------------ //
        # A slice describes the N3 path, so it only exists when that path really
        # crosses the fabric.
        if pair.uses_transport_n3:
            suffix = "" if pair.ordinal == 1 else f"-{pair.ordinal}"
            slices.append(
                {
                    "name": f"urllc-gaming{suffix}",
                    "type": "mesh",
                    "endpoints": [gnb, pair.core_plan.node_upf],
                    "sla": {
                        "vlan": pair.vlan_n3,
                        "priority": 65000,
                        "latency_max": 5.0,
                    },
                }
            )

    # ------------------------------------------------------------------ #
    # One AMF host and one UPF host per CORE.
    #
    # A core is one NF set however many radios point at it, so the radios of a
    # core terminate in the same two fabric hosts: the AMF host gets one port and
    # one /30 per radio (different entry points, different paths), and the UPF
    # host multiplexes them on a single trunk port with one VLAN per radio.  A
    # single radio still produces h2/h3 exactly as before.
    #
    # A host exists only when its half is attached to the fabric AND at least one
    # radio sends that plane through it: a fabric host with no radio on it would
    # be a node nothing can reach.
    # ------------------------------------------------------------------ #
    for core_plan in plan.cores:
        radios = plan.pairs_for_core(core_plan.core.id)

        n2_radios = [radio for radio in radios if radio.n2_switch is not None]
        if n2_radios and core_plan.amf_switch is not None:
            amf = core_plan.node_amf
            switch = core_plan.amf_switch
            amf_ips: list[str] = []
            amf_routes: dict[str, Any] = {}
            for index, radio in enumerate(n2_radios, start=1):
                suffix = "" if index == 1 else f"-{radio.pair.gnb.id}"
                # Route names are labels, but keeping the reference spelling for
                # the first radio makes the rendered topology byte-comparable
                # with the committed one.
                amf_route = "amf-gnb" if index == 1 else f"amf-gnb-{radio.pair.gnb.id}"
                amf_ips.append(radio.amf_gnb_link_ip)
                amf_routes[amf_route] = {
                    "dst": radio.n2_access_net,
                    "via": _addr_only(radio.gnb_amf_link_ip),
                    "dev": "",
                }
                links.append(
                    {
                        "link_id": link_ids.new(f"link-{amf}-{switch}{suffix}"),
                        "src": amf,
                        "src_port": index,
                        "dst": switch,
                        "dst_port": ports.next(switch),
                        "profile": "slow_access",
                    }
                )
            if amf in nodes:
                raise RenderError(
                    f"transport.topology: the packaged topology already defines a "
                    f"node {amf!r}, which is the AMF gateway host; rename it"
                )
            nodes[amf] = {
                "type": "host",
                "labels": {"nf_type": "amf"},
                "ip": list(amf_ips),
                "mac": [
                    fabric_mac(core_plan.ordinal, "amf"),
                ]
                * len(amf_ips),
                "interfaces": {
                    core_plan.mn_if_n2_amf: {
                        "ip": core_plan.mininet_n2_gw_ip,
                        "origin": "multus",
                    }
                },
                "routes": amf_routes,
            }

        n3_radios = [radio for radio in radios if radio.n3_switch is not None]
        if n3_radios and core_plan.upf_switch is not None:
            upf = core_plan.node_upf
            switch = core_plan.upf_switch
            upf_vlans: list[dict[str, Any]] = []
            upf_routes: dict[str, Any] = {}
            upf_trunks: list[int] = []
            upf_link_id = link_ids.new(f"link-{upf}-{switch}")
            for index, radio in enumerate(n3_radios, start=1):
                upf_route = "upf1-gnb" if index == 1 else f"upf-gnb-{radio.pair.gnb.id}"
                upf_vlans.append(
                    {
                        "vlan_id": radio.vlan_n3,
                        "parent_idx": 0,
                        "ip": radio.upf_gnb_link_ip,
                    }
                )
                upf_routes[upf_route] = {
                    "dst": radio.n3_access_net,
                    "via": _addr_only(radio.gnb_upf_link_ip),
                    "dev_ref": {"link_id": upf_link_id, "vlan": radio.vlan_n3},
                }
                upf_trunks.append(radio.vlan_n3)

            if upf in nodes:
                raise RenderError(
                    f"transport.topology: the packaged topology already defines a "
                    f"node {upf!r}, which is the UPF gateway host; rename it"
                )
            nodes[upf] = {
                "type": "host",
                "labels": {"nf_type": "upf"},
                "ip": [""] * max(1, len(upf_vlans)),
                "mac": [fabric_mac(core_plan.ordinal, "upf")],
                "interfaces": {
                    core_plan.mn_if_n3_upf: {
                        "ip": core_plan.mininet_n3_gw_ip,
                        "origin": "multus",
                    }
                },
                "vlan_subinterfaces": upf_vlans,
                "routes": upf_routes,
            }
            # One trunk port carries every radio's VLAN.
            links.append(
                {
                    "link_id": upf_link_id,
                    "src": upf,
                    "src_port": 1,
                    "dst": switch,
                    "dst_port": ports.next(switch),
                    "profile": "n3_access",
                    "vlan_mode": "trunk",
                    "vlan_trunks": sorted(upf_trunks),
                }
            )

    # The topology document is extended, not replaced: its metadata, switches,
    # links, QoS profiles and any hosts it defines stay.  Two things are always
    # ours -- the controller (the chart supplies ONOS, and this makes the file
    # readable on its own) and `spec.vlan`, which the generated N3 trunks need
    # even when the document does not use VLANs itself.
    spec = document.setdefault("spec", {})
    if not spec.get("vlan"):
        spec["vlan"] = True
    qos = document.setdefault("qos_profiles", {})
    for name, values in QOS_PROFILES.items():
        qos.setdefault(name, dict(values))
    document["controllers"] = {
        "c0": {
            "controller_class": "RemoteController",
            "ip": onos_fqdn(transport_ns),
            "port": ONOS_PORT,
        }
    }
    document["nodes"] = nodes
    document["links"] = links
    document["slices"] = slices
    return document


def _addr_only(cidr: str) -> str:
    return cidr.split("/", 1)[0]


def _host_cidr(network: str, host: int) -> str:
    """``10.0.<2i>.0/24`` + host -> ``10.0.<2i>.<host>/24``."""
    base = network.rsplit(".", 1)[0]
    return f"{base}.{host}/24"
