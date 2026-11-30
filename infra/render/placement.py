"""Desired placement: which node labels a component needs, and where it applies.

One document, rendered once, consumed by three things: the `place-*` step (which
writes the labels and taints), the post-install patch step (which sets the
nodeSelector), and the tests.  Keeping it in one place is what stops the label
spelling from drifting between the renderer, the patch and the manifest.

Why labels and not hostnames: the RIC/SMO charts expose no nodeSelector at all,
so placement has to be injected after the fact -- and a nodeSelector on
`kubernetes.io/hostname` cannot express "any of these three nodes", while
`ka6g.io/<component>: "true"` can, and keeps working when a node is added.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra

#: Namespaces each component creates workloads in.  Placement patches every
#: Deployment/StatefulSet/DaemonSet/CronJob found here.
NAMESPACES: dict[str, tuple[str, ...]] = {
    "chartmuseum": ("registry",),
    "mcp_server": ("kubernetes-mcp-server",),
    "influxdb": ("database",),
    "grafana": ("database",),
    "near_rt_ric": ("ricplt", "ricinfra", "ricaux"),
    "non_rt_ric": (
        "nonrtric",
        "onap",
        "smo",
        "strimzi-system",
        "mariadb-operator",
        "openebs",
        "network",
    ),
}

#: Label the `ric-dep` installer looks for when it creates its static volumes.
LOCAL_STORAGE_LABEL = "local-storage"


def render(infra: Infra) -> dict[str, Any]:
    components: dict[str, Any] = {}

    for name, comp in infra.components.placements():
        if not comp.enabled:
            continue
        components[name] = {
            "label": infra.placement_label(name),
            "value": "true",
            "nodes": list(comp.nodes),
            "namespaces": list(NAMESPACES.get(name, ())),
        }

    for instance in infra.components.vllm:
        components[f"vllm-{instance.name}"] = {
            "label": instance.label,
            "value": "true",
            "nodes": list(instance.nodes),
            "namespaces": [instance.namespace],
        }

    extra_node_labels: dict[str, dict[str, str]] = {}
    if infra.components.near_rt_ric.enabled:
        for node in infra.components.near_rt_ric.nodes:
            extra_node_labels.setdefault(node, {})[LOCAL_STORAGE_LABEL] = "enable"

    return {
        "components": components,
        "extraNodeLabels": extra_node_labels,
        # Used by the patch step: a placement that allows every node needs no
        # nodeSelector, and applying one would only force a pointless rollout.
        "allNodes": list(infra.nodes),
    }


def node_selector(infra: Infra, component: str) -> dict[str, str]:
    """The nodeSelector for a component, empty when it is not placed.

    Used by renderers whose chart accepts a nodeSelector as a value, so the
    workload is placed at creation time instead of being patched afterwards.
    For `local-path`/`WaitForFirstConsumer` volumes that distinction matters:
    the PV binds to whichever node the first pod lands on.
    """
    comp = dict(infra.components.placements()).get(component)
    nodes = getattr(comp, "nodes", ()) if comp is not None else ()
    if not nodes:
        return {}
    return {infra.placement_label(component): "true"}
