"""Mininet chart values, generated from the address plan.

One Mininet pod carries the gateways for **every** gNB/core pair: each pair
contributes four (or five, with the slice-2 N3 path) interfaces, all backed by
the single ``nad-mininet`` macvlan.  The topology file attaches them to
different fabric hosts, so the pairs stay isolated even though they share the
pod.

Adding or removing a pair changes this list, which means the pod is recreated
and **all** pairs lose their data path for a moment.  ``plan`` warns about it.
"""

from __future__ import annotations

from typing import Any

from ..addressing import AddressPlan

#: Image path inside the registry.  The tag is part of the image name because
#: the mininet chart exposes repository and tag separately.
MININET_IMAGE = "twinlink-mininet"
MININET_TAG = "runtime-v2"

ONOS_PORT = 6653
ONOS_API_PORT = 8181
ONOS_USER = "onos"
ONOS_PASSWORD = "rocks"


def render(plan: AddressPlan) -> dict[str, Any]:
    testbed = plan.testbed
    transport = testbed.transport
    if not transport.enabled:
        raise ValueError("transport network is disabled: no Mininet values to render")

    if not transport.node:  # pragma: no cover - guarded by config validation
        raise ValueError("transport.node is required when the transport is enabled")

    networks: list[dict[str, Any]] = []
    # Core side: ONE pair of interfaces per core, however many radios attach.
    for core_plan in plan.cores:
        radios = plan.pairs_for_core(core_plan.core.id)
        if not radios or not radios[0].uses_transport:
            continue
        networks.append(
            {
                "name": "nad-mininet",
                "interface": core_plan.mn_if_n2_amf,
                "ips": [core_plan.mininet_n2_gw_ip],
            }
        )
        networks.append(
            {
                "name": "nad-mininet",
                "interface": core_plan.mn_if_n3_upf,
                "ips": [core_plan.mininet_n3_gw_ip],
            }
        )
    # Radio side: one pair of interfaces per gNB, so each radio gets its own
    # entry point into the emulated fabric.
    for pair in plan.pairs:
        if not pair.uses_transport:
            continue
        networks.append(
            {
                "name": "nad-mininet",
                "interface": pair.mn_if_n2_gnb,
                "ips": [pair.gnb_access_n2_gw + "/24"],
            }
        )
        networks.append(
            {
                "name": "nad-mininet",
                "interface": pair.mn_if_n3_gnb,
                "ips": [pair.gnb_access_n3_gw + "/24"],
            }
        )
    return {
        "image": {
            "repository": f"{testbed.cluster.registry}/{MININET_IMAGE}",
            "tag": MININET_TAG,
            "pullPolicy": "IfNotPresent",
        },
        "replicaCount": 1,
        "env": "development",
        "mode": "standalone",
        "scriptName": "/app/src/main.py",
        "scriptFlags": ["--topology", "/config/topology.json"],
        "hostNetwork": False,
        "privileged": True,
        "nodeSelector": {"kubernetes.io/hostname": transport.node},
        # NAD parent NIC: per site, never assume "ens18".
        "nad": {
            "name": "nad-mininet",
            "master": testbed.cni_iface(transport.node),
        },
        "podAnnotations": {
            # NOTE: no `ovn.kubernetes.io/ip_address` here on purpose.  Pinning a
            # literal pod IP only works when it falls inside the cluster's pod
            # CIDR, which is a site-specific detail this runner must not assume.
            # Let OVN IPAM allocate the pod address.
            "k8s.v1.cni.cncf.io/networks": _networks_annotation(networks),
        },
        "onosAddress": f"onos-service.{transport.namespace}.svc.cluster.local",
        "onosPort": str(ONOS_PORT),
        "onosApiPort": str(ONOS_API_PORT),
        "onosAuth": {"user": ONOS_USER, "password": ONOS_PASSWORD},
    }


def _networks_annotation(networks: list[dict[str, Any]]) -> str:
    """Multus pod annotation, one JSON object per line for readability."""
    lines = [
        '      { "name": "%s", "interface": "%s", "ips": ["%s"] }'
        % (n["name"], n["interface"], n["ips"][0])
        for n in networks
    ]
    return "[\n" + ",\n".join(lines) + "\n    ]"
