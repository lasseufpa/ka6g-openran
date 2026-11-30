"""Kubernetes MCP server: values for the upstream OCI chart.

The chart is published as `oci://ghcr.io/containers/charts/kubernetes-mcp-server`
(the repo only carried a values file, no chart source).  Read-only, `core`
toolset, no ingress: it is reached over a NodePort or by port-forward, and the
RBAC that scopes what it can see is applied separately from
`k8s/mcp-server/mcp-cluster-reader.yaml`.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra

CHART = "oci://ghcr.io/containers/charts/kubernetes-mcp-server"
RELEASE = "kubernetes-mcp-server"
NAMESPACE = "kubernetes-mcp-server"
PORT = 8080


def render(infra: Infra) -> dict[str, Any]:
    from .placement import node_selector

    mcp = infra.components.mcp_server
    service: dict[str, Any] = {"type": "ClusterIP", "port": PORT}
    if mcp.node_port is not None:
        service["type"] = "NodePort"
        service["nodePort"] = mcp.node_port

    values: dict[str, Any] = {
        "ingress": {"enabled": False},
        "config": {
            "port": str(PORT),
            "read_only": True,
            "toolsets": ["core"],
        },
        "service": service,
    }
    selector = node_selector(infra, "mcp_server")
    if selector:
        values["nodeSelector"] = selector
    return values
