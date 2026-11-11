"""Generate the Mininet topology for the whole scenario.

The committed ``tn-mininet-charts/mininet/files/topology.json`` is the
*reference* for pair 1.  This module regenerates it from the address plan and
extends it with one host triad per additional gNB/core pair.

Why generate instead of template: the Mininet engine attaches a topology host's
interface to a pod interface **by name** (``engine.py:setup_multus_intfs``), so
the host names, the interface names and the pod annotations
(``runner/render/mininet.py``) are one contract that must never drift.

Path isolation between pairs
----------------------------

Every pair gets its own

* host triad (gNB / AMF / UPF),
* attach ports on the shared switches ``s1``/``s2``/``s5``/``s6``,
* VLAN inside the fabric (10, 30, ...),
* ``192.168.<n>.0/24`` link block for the internal /30 point-to-point links.

The fabric itself (``s3``/``s4`` and the inter-switch links) is shared, so the
paths differ at the access edges but are **not** link-disjoint end to end.
"""

from __future__ import annotations

from typing import Any

from ..addressing import AddressPlan

#: Kept from the reference topology; the Mininet runtime reads both.
TOPOLOGY_NAME = "5g-slice-performance-topology"
TOPOLOGY_VERSION = "2.6.0"

ONOS_PORT = 6653

#: Link profiles.  Values match the reference topology (no shaping by default).
QOS_PROFILES: dict[str, dict[str, Any]] = {
    "fast_access": {"bw": 10000, "delay": "0ms", "loss": 0},
    "slow_access": {"bw": 10000, "delay": "0ms", "loss": 0},
    "high_speed": {"bw": 10000, "delay": "0ms", "loss": 0},
    "n3_transport": {"bw": 10000, "delay": "0ms", "loss": 0},
    "n3_access": {"bw": 10000, "delay": "0ms", "loss": 0},
    "low_speed": {"bw": 10000, "delay": "0ms", "loss": 0},
}

#: The static switch fabric, identical for every deployment.
#: (link_id, src, src_port, dst, dst_port, profile)
FABRIC_LINKS: tuple[tuple[str, str, int, str, int, str], ...] = (
    ("link-s1-s3", "s1", 2, "s3", 1, "high_speed"),
    ("link-s1-s4", "s1", 3, "s4", 1, "low_speed"),
    ("link-s2-s3", "s2", 2, "s3", 2, "fast_access"),
    ("link-s2-s4", "s2", 3, "s4", 2, "n3_transport"),
    ("link-s5-s3", "s5", 2, "s3", 3, "high_speed"),
    ("link-s5-s4", "s5", 3, "s4", 3, "low_speed"),
    ("link-s6-s3", "s6", 2, "s3", 4, "high_speed"),
    ("link-s6-s4", "s6", 3, "s4", 4, "n3_transport"),
    ("link-s7-s3", "s7", 2, "s3", 5, "low_speed"),
    ("link-s7-s4", "s7", 3, "s4", 5, "low_speed"),
)

SWITCHES = ("s1", "s2", "s3", "s4", "s5", "s6", "s7")

#: Host MAC codes.  Reusing these exact values keeps pair 1 byte-identical to
#: the reference file; the pair ordinal goes in an earlier octet, so a later
#: pair can never collide with an earlier one.
_MAC_CODES = {"gnb_a": 0x11, "gnb_b": 0x15, "amf": 0x22, "upf": 0x33}


def onos_fqdn(namespace: str) -> str:
    return f"onos-service.{namespace}.svc.cluster.local"


def pair_switch_port(ordinal: int) -> int:
    """Switch port used by a pair's access links.

    Ports 1-3 of ``s1``/``s2``/``s5``/``s6``/``s7`` are taken by the reference
    pair and by the two fabric uplinks, so later pairs start at port 4.
    """
    return 1 if ordinal == 1 else 2 + ordinal


def fabric_mac(ordinal: int, role: str) -> str:
    code = _MAC_CODES[role]
    return f"00:00:00:{ordinal - 1:02x}:00:{code:02x}"


def render_topology(plan: AddressPlan) -> dict[str, Any]:
    """Build the topology document for every pair that uses the transport."""
    if not plan.testbed.transport.enabled:
        raise ValueError("transport network is disabled: no topology to render")

    transport_ns = plan.testbed.transport.namespace
    nodes: dict[str, Any] = {}
    links: list[dict[str, Any]] = []
    slices: list[dict[str, Any]] = []

    for pair in plan.pairs:
        if not pair.uses_transport:
            continue

        port = pair_switch_port(pair.ordinal)
        gnb, amf, upf = pair.node_gnb, pair.node_amf, pair.node_upf

        # ---- gNB ------------------------------------------------------ //
        gnb_vlans = [
            {"vlan_id": pair.vlan_n3, "parent_idx": 1, "ip": pair.gnb_upf_link_ip}
        ]
        gnb_routes: dict[str, Any] = {
            "gnb-amf": {
                "dst": pair.n2_block,
                "via": _addr_only(pair.amf_gnb_link_ip),
                "dev": "",
            },
            "gnb-upf1": {
                "dst": pair.n3_block,
                "via": _addr_only(pair.upf_gnb_link_ip),
                "dev_ref": {"link_id": f"link-{gnb}-s2", "vlan": pair.vlan_n3},
            },
        }

        nodes[gnb] = {
            "type": "host",
            "labels": {"nf_type": "gnb"},
            "ip": [pair.gnb_amf_link_ip, ""],
            "mac": [fabric_mac(pair.ordinal, "gnb_a"), fabric_mac(pair.ordinal, "gnb_b")],
            "interfaces": {
                pair.mn_if_n2_gnb: {
                    "ip": _host_cidr(pair.n2_access_net, 254),
                    "origin": "multus",
                },
                pair.mn_if_n3_gnb: {
                    "ip": _host_cidr(pair.n3_access_net, 254),
                    "origin": "multus",
                },
            },
            "vlan_subinterfaces": gnb_vlans,
            "routes": gnb_routes,
        }

        # ---- AMF ------------------------------------------------------ //
        # One AMF host and one UPF host per CORE (see the loop after this one):
        # a core is a single NF set, so every radio attached to it terminates in
        # the same two hosts.  Only the per-radio gNB host lives here.
        # ---- gNB access links ----------------------------------------- //
        links.append(
            {
                "link_id": f"link-{gnb}-s1",
                "src": gnb,
                "src_port": 1,
                "dst": "s1",
                "dst_port": port,
                "profile": "fast_access",
            }
        )
        links.append(
            {
                "link_id": f"link-{gnb}-s2",
                "src": gnb,
                "src_port": 2,
                "dst": "s2",
                "dst_port": port,
                "profile": "n3_access",
                "vlan_mode": "trunk",
                "vlan_trunks": [pair.vlan_n3],
            }
        )

        # ---- named slices (metadata for the SDN apps) ------------------ //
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
    # ------------------------------------------------------------------ #
    for core_plan in plan.cores:
        radios = plan.pairs_for_core(core_plan.core.id)
        if not radios or not radios[0].uses_transport:
            continue

        amf, upf = core_plan.node_amf, core_plan.node_upf
        amf_ips: list[str] = []
        amf_routes: dict[str, Any] = {}
        upf_vlans: list[dict[str, Any]] = []
        upf_routes: dict[str, Any] = {}
        upf_trunks: list[int] = []

        for index, radio in enumerate(radios, start=1):
            suffix = "" if index == 1 else f"-{radio.pair.gnb.id}"
            # Route names are labels, but keeping the reference spelling for the
            # first radio makes the rendered topology byte-comparable with the
            # committed one.
            amf_route = "amf-gnb" if index == 1 else f"amf-gnb-{radio.pair.gnb.id}"
            upf_route = "upf1-gnb" if index == 1 else f"upf-gnb-{radio.pair.gnb.id}"
            amf_ips.append(radio.amf_gnb_link_ip)
            amf_routes[amf_route] = {
                "dst": radio.n2_access_net,
                "via": _addr_only(radio.gnb_amf_link_ip),
                "dev": "",
            }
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
                "dev_ref": {"link_id": f"link-{upf}-s6", "vlan": radio.vlan_n3},
            }
            upf_trunks.append(radio.vlan_n3)
            links.append(
                {
                    "link_id": f"link-{amf}-s5{suffix}",
                    "src": amf,
                    "src_port": index,
                    "dst": "s5",
                    "dst_port": pair_switch_port(radio.ordinal),
                    "profile": "slow_access",
                }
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

        # One trunk port into s6 carries every radio's VLAN.
        links.append(
            {
                "link_id": f"link-{upf}-s6",
                "src": upf,
                "src_port": 1,
                "dst": "s6",
                "dst_port": pair_switch_port(radios[0].ordinal),
                "profile": "n3_access",
                "vlan_mode": "trunk",
                "vlan_trunks": sorted(upf_trunks),
            }
        )

    for link_id, src, src_port, dst, dst_port, profile in FABRIC_LINKS:
        links.append(
            {
                "link_id": link_id,
                "src": src,
                "src_port": src_port,
                "dst": dst,
                "dst_port": dst_port,
                "profile": profile,
            }
        )

    for index, switch in enumerate(SWITCHES, start=1):
        nodes[switch] = {
            "type": "switch",
            "dpid": f"{index:016d}",
            "protocol": "OpenFlow13",
        }

    return {
        "metadata": {"name": TOPOLOGY_NAME, "version": TOPOLOGY_VERSION},
        "spec": {"vlan": True},
        "qos_profiles": {name: dict(values) for name, values in QOS_PROFILES.items()},
        "controllers": {
            "c0": {
                "controller_class": "RemoteController",
                "ip": onos_fqdn(transport_ns),
                "port": ONOS_PORT,
            }
        },
        "nodes": nodes,
        "links": links,
        "slices": slices,
    }


def _addr_only(cidr: str) -> str:
    return cidr.split("/", 1)[0]


def _host_cidr(network: str, host: int) -> str:
    """``10.0.<2i>.0/24`` + host -> ``10.0.<2i>.<host>/24``."""
    base = network.rsplit(".", 1)[0]
    return f"{base}.{host}/24"
