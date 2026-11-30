"""InfluxDB 2 (and Grafana), plus the platform contract the runner reads.

Two things here are load-bearing and easy to get wrong:

* The metrics buckets are created by the installer after the server is up, **not**
  by the chart's `initScripts` and **not** by `adminUser.bucket`.  That setting is
  the admin account's default bucket; a previous deployment pointed the xApp at it
  and 53k KPI points landed somewhere nothing reads, with no error anywhere.
  `initScripts` were tried first and crash the pod: the influxdb entrypoint runs
  user scripts during its setup phase, when the temporary server is on :9999 and
  the real one has not bound 8086 yet, so every attempt fails with "connection
  refused" and the entrypoint wipes the engine directory on retry -- a permanent
  CrashLoopBackOff.
* `platform/ka6g-platform` is the contract `runner/observability.py` already
  looks for (precedence 3), so the scenario deployer discovers the endpoint
  instead of being told it a second time.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra

NAMESPACE = "database"
RELEASE = "influxdb2"
PLATFORM_NAMESPACE = "platform"
PLATFORM_CONFIGMAP = "ka6g-platform"

#: Bucket the KPM xApp writes to; also the runner's default.
METRICS_BUCKET = "ran_metrics"


def values(infra: Infra) -> dict[str, Any]:
    from .placement import node_selector

    influx = infra.components.influxdb

    out: dict[str, Any] = {
        "service": {
            "type": "NodePort",
            "port": 8086,
            "targetPort": 8086,
            "nodePort": influx.node_port,
        },
        "persistence": {
            "enabled": True,
            "storageClass": infra.cluster.registry.storage_class,
            "accessMode": "ReadWriteOnce",
            "size": influx.size,
        },
        "adminUser": {
            "organization": influx.org,
            # The admin account's default bucket.  Not the metrics bucket: see
            # the module docstring.
            "bucket": "default",
            "retention_policy": influx.retention,
            "user": influx.admin_user,
            "password": influx.admin_password,
            "token": influx.token,
        },
    }
    selector = node_selector(infra, "influxdb")
    if selector:
        out["nodeSelector"] = selector
    return out


def grafana_values(infra: Infra) -> dict[str, Any]:
    from .placement import node_selector

    grafana = infra.components.grafana
    out: dict[str, Any] = {
        "service": {
            "type": "NodePort",
            "port": 3000,
            "targetPort": 3000,
            "nodePort": grafana.node_port,
        },
        "persistence": {"type": "pvc", "enabled": True},
    }
    selector = node_selector(infra, "grafana")
    if selector:
        out["nodeSelector"] = selector
    return out


def platform_configmap(infra: Infra) -> list[dict[str, Any]]:
    """The endpoint contract, so `runner` needs no environment variables."""
    influx = infra.components.influxdb
    bucket = METRICS_BUCKET if METRICS_BUCKET in influx.buckets else influx.buckets[0]

    namespace = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": PLATFORM_NAMESPACE},
    }
    configmap = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": PLATFORM_CONFIGMAP,
            "namespace": PLATFORM_NAMESPACE,
        },
        "data": {
            "influx.url": influx_url(infra),
            "influx.org": influx.org,
            "influx.bucket": bucket,
            "influx.token": influx.token,
        },
    }
    return [namespace, configmap]


def influx_url(infra: Infra) -> str:
    return f"http://{infra.cluster.api_address}:{infra.components.influxdb.node_port}"
