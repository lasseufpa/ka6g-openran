"""Mininet chart values, generated from the address plan.

One Mininet pod carries the gateway for **every** gNB/core path: each one
contributes a gateway host in the topology (see :mod:`runner.render.topology`)
whose ``origin: multus`` interfaces become pod interfaces on the single
``nad-mininet`` macvlan.

The chart derives the Multus annotation from ``exposedNodes`` -- the hosts it
must hand to the pod -- so this renderer states *which hosts are attachment
points* and the topology states *what addresses they carry*.  There is no second
address list to drift, and a host that no pod talks to (a direct-plane gNB has
no host at all) is simply not in the list.

Adding or removing a path changes this list, which means the pod is recreated and
**all** paths lose their data path for a moment.  ``plan`` warns about it.
"""

from __future__ import annotations

from typing import Any

from ..addressing import AddressPlan
from .topology import render_topology

#: Image path inside the registry.  The tag is part of the image name because
#: the mininet chart exposes repository and tag separately.  It must be a
#: runtime that understands the topology contract this renderer emits
#: (``exposedNodes`` + ``origin: multus`` interfaces); the chart's own default
#: is the same tag, and it is what the live deployment runs.
MININET_IMAGE = "twinlink-mininet"
MININET_TAG = "runtime-v3-germany"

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

    # The topology is the single source of truth for attachment points: every
    # host it defines exists because some pod talks to it, and every one of its
    # `origin: multus` interfaces must be attached here.
    document = render_topology(plan)
    exposed = sorted(
        name
        for name, node in document["nodes"].items()
        if node.get("type") == "host"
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
        # The chart builds the Multus annotation from these hosts, in the order
        # they appear here.  Names must be topology HOSTS, never switches.
        "exposedNodes": exposed,
        # Only the runner's own annotations go here; the chart's `podAnnotations`
        # defaults (the OVN address pin) merge on top and stay as they are.
        "podAnnotations": {},
        "onosAddress": f"onos-service.{transport.namespace}.svc.cluster.local",
        "onosPort": str(ONOS_PORT),
        "onosApiPort": str(ONOS_API_PORT),
        "onosAuth": {"user": ONOS_USER, "password": ONOS_PASSWORD},
    }
