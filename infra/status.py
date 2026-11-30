"""Reporting: what exists, where it runs, and how to reach it.

Read-only.  Deliberately does not re-implement the health gates -- the reconcile
loop (``ops/``) owns "is the 5G stack healthy"; this answers "did the platform
install land, and what are its endpoints".
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from .config import Infra
from .sh import Runner


def node_rows(sh: Runner) -> list[list[str]]:
    raw = sh.capture(
        [
            "kubectl",
            "get",
            "nodes",
            "-o",
            "json",
        ],
        check=False,
    )
    rows: list[list[str]] = []
    try:
        items = json.loads(raw).get("items") or []
    except json.JSONDecodeError:
        return rows
    for item in items:
        name = item["metadata"]["name"]
        ready = "Ready" if _ready(item) else "NotReady"
        version = item.get("status", {}).get("nodeInfo", {}).get("kubeletVersion", "")
        gpu = (item.get("status", {}).get("allocatable") or {}).get("nvidia.com/gpu", "-")
        labels = item["metadata"].get("labels") or {}
        placed = ",".join(
            key.split("/", 1)[-1] for key in sorted(labels) if key.startswith("ka6g.io/")
        )
        rows.append([name, ready, version, f"gpu={gpu}", placed or "-"])
    return rows


def workload_rows(sh: Runner, desired: Mapping[str, Any]) -> list[list[str]]:
    rows: list[list[str]] = []
    for component, spec in (desired.get("components") or {}).items():
        for namespace in spec["namespaces"]:
            raw = sh.capture(
                ["kubectl", "-n", namespace, "get", "deploy,sts", "-o", "json"], check=False
            )
            try:
                items = json.loads(raw).get("items") or []
            except json.JSONDecodeError:
                continue
            for item in items:
                wanted = item.get("spec", {}).get("replicas") or 0
                ready = item.get("status", {}).get("readyReplicas") or 0
                rows.append(
                    [
                        component,
                        f"{namespace}/{item['metadata']['name']}",
                        f"{ready}/{wanted}",
                    ]
                )
    return rows


def endpoints(infra: Infra) -> list[tuple[str, str]]:
    components = infra.components
    api = infra.cluster.api_address
    out: list[tuple[str, str]] = [
        ("kubernetes api", f"https://{api}:6443"),
        ("registry", f"http://{infra.registry_endpoint}/v2/"),
    ]
    if components.chartmuseum.enabled:
        out.append(("chartmuseum", infra.chartmuseum_endpoint))
    if components.mcp_server.enabled:
        if components.mcp_server.node_port:
            out.append(("mcp server", f"http://{api}:{components.mcp_server.node_port}/"))
        else:
            out.append(
                (
                    "mcp server",
                    "kubectl -n kubernetes-mcp-server port-forward svc/kubernetes-mcp-server 8080:8080",
                )
            )
    if components.influxdb.enabled:
        out.append(("influxdb", f"http://{api}:{components.influxdb.node_port}"))
    if components.grafana.enabled:
        out.append(("grafana", f"http://{api}:{components.grafana.node_port}"))
    if components.near_rt_ric.enabled:
        out.append(("near-rt ric a1 (kong)", f"http://{api}:32080/a1mediator/A1-P/v2/healthcheck"))
        out.append(
            (
                "near-rt ric e2 (in cluster)",
                "service-ricplt-e2term-sctp-alpha.ricplt.svc:36422 (SCTP)",
            )
        )
    if components.non_rt_ric.enabled:
        out.append(("non-rt ric (kong)", f"http://{api}:32082"))
    for instance in components.vllm:
        url = (
            f"http://{api}:{instance.node_port}"
            if instance.node_port
            else f"kubectl -n {instance.namespace} port-forward svc/{instance.name}-service "
            f"{instance.service_port}:{instance.service_port}"
        )
        out.append((f"vllm/{instance.name}", url))
    return out


def _ready(item: Mapping[str, Any]) -> bool:
    for condition in item.get("status", {}).get("conditions") or []:
        if condition.get("type") == "Ready":
            return condition.get("status") == "True"
    return False
