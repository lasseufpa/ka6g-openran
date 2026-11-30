"""ChartMuseum: the Helm repository the two RICs pull their charts from.

Rendered rather than applied from `k8s/chartmuseum/chartmuseum.yaml` so the node,
the NodePort and the size come from the config instead of being hardcoded to
one machine and one port.  The live cluster still runs exactly what the static
file describes; this is what a reinstall would produce.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra

NAMESPACE = "registry"
IMAGE = "chartmuseum/chartmuseum:latest"


def render(infra: Infra) -> list[dict[str, Any]]:
    chart = infra.components.chartmuseum
    labels = {"app": "chartmuseum"}

    namespace = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": NAMESPACE},
    }

    pvc = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "chartmuseum-pvc", "namespace": NAMESPACE},
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "storageClassName": infra.cluster.registry.storage_class,
            "resources": {"requests": {"storage": chart.size}},
        },
    }

    pod_spec: dict[str, Any] = {
        "containers": [
            {
                "name": "chartmuseum",
                "image": IMAGE,
                "imagePullPolicy": "IfNotPresent",
                "ports": [{"name": "http", "containerPort": 8080}],
                "env": [
                    {"name": "STORAGE", "value": "local"},
                    {"name": "STORAGE_LOCAL_ROOTDIR", "value": "/charts"},
                    {"name": "ALLOW_OVERWRITE", "value": "true"},
                    {"name": "DEBUG", "value": "1"},
                ],
                "resources": {
                    "requests": {"cpu": "100m", "memory": "256Mi"},
                    "limits": {"cpu": "500m", "memory": "1Gi"},
                },
                "livenessProbe": {
                    "httpGet": {"path": "/health", "port": "http"},
                    "initialDelaySeconds": 10,
                    "periodSeconds": 15,
                },
                "readinessProbe": {
                    "httpGet": {"path": "/health", "port": "http"},
                    "initialDelaySeconds": 5,
                    "periodSeconds": 10,
                },
                "volumeMounts": [{"name": "charts", "mountPath": "/charts"}],
            }
        ],
        "volumes": [
            {"name": "charts", "persistentVolumeClaim": {"claimName": "chartmuseum-pvc"}}
        ],
    }
    selector = _node_selector(infra, "chartmuseum")
    if selector:
        pod_spec["nodeSelector"] = selector

    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "chartmuseum", "namespace": NAMESPACE, "labels": labels},
        "spec": {
            "replicas": 1,
            # ReadWriteOnce volume: two replicas would race for it, and a
            # rolling update would wedge with the new pod Pending.
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": labels},
            "template": {
                "metadata": {"labels": labels},
                "spec": pod_spec,
            },
        },
    }

    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": "chartmuseum-service", "namespace": NAMESPACE},
        "spec": {
            "type": "NodePort",
            "selector": labels,
            "ports": [
                {
                    "name": "http",
                    "port": 8080,
                    "targetPort": "http",
                    "nodePort": chart.node_port,
                }
            ],
        },
    }

    return [namespace, pvc, deployment, service]


def _node_selector(infra: Infra, component: str) -> dict[str, str]:
    from .placement import node_selector

    return node_selector(infra, component)
