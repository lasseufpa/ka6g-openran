"""Resolve the observability endpoints from the cluster, not from the config.

The platform installer (Kubernetes, MCP servers, InfluxDB, the NVIDIA operator,
...) is expected to own these values, so asking the user to retype them in
``testbed.yaml`` would be both redundant and a new source of drift.

Resolution order, first hit wins:

1. ``KA6G_INFLUX_URL`` / ``_ORG`` / ``_BUCKET`` / ``_TOKEN`` environment
   variables -- explicit override for CI or a one-off experiment;
2. ``cluster.influx_bucket`` from ``testbed.yaml`` -- the bucket this scenario's
   xApps write to.  It is stated rather than discovered on purpose: see
   :data:`DEFAULT_BUCKET` for what happens when it is guessed;
3. the platform contract ConfigMap ``ka6g-platform`` (see :data:`PLATFORM_CM`),
   which the installer should publish once it exists;
4. direct inspection of the InfluxDB already running in the cluster (url, org,
   token -- NOT the bucket);
5. hard failure naming all of the above.

The xApps consume the **in-cluster Service** URL rather than a NodePort
hairpin: it needs no knowledge of any node IP and it is what the ONOS chart
already does.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

from .errors import ConfigError
from .sh import Runner

#: Contract for the future platform installer.
PLATFORM_NAMESPACE = "platform"
PLATFORM_CM = "ka6g-platform"

#: Where the current deployment keeps InfluxDB (a plain helm install, not the
#: platform installer).
DEFAULT_NAMESPACE = "database"
DEFAULT_STATEFULSET = "influxdb2"
DEFAULT_SERVICE = "influxdb2"
DEFAULT_PORT = 8086
DEFAULT_SECRET = "influxdb2-auth"
DEFAULT_TOKEN_KEY = "admin-token"

#: The bucket the xApps write to, and the one every consumer reads (descriptor
#: templates, the xApp charts, the initScripts that create it with a 48h
#: retention).  It is NOT discoverable from the InfluxDB install: the
#: influxdb2 Helm chart's ``adminUser.bucket`` is the admin account's *default*
#: bucket (``default`` on this testbed), which is a different thing.  Mirroring
#: that value silently pointed every KPM indication at the wrong bucket while
#: the write still succeeded, so nothing reported an error.
DEFAULT_BUCKET = "ran_metrics"

ENV = {
    "url": "KA6G_INFLUX_URL",
    "org": "KA6G_INFLUX_ORG",
    "bucket": "KA6G_INFLUX_BUCKET",
    "token": "KA6G_INFLUX_TOKEN",
}


@dataclass(frozen=True)
class InfluxEndpoint:
    url: str
    org: str
    bucket: str
    token: str
    source: str

    def as_env(self) -> dict[str, str]:
        return {
            "INFLUX_URL": self.url,
            "INFLUX_ORG": self.org,
            "INFLUX_BUCKET": self.bucket,
            "INFLUX_TOKEN": self.token,
        }


def resolve(sh: Runner, *, bucket: str | None = None) -> InfluxEndpoint:
    """Find the InfluxDB endpoint, or explain why it could not.

    ``bucket`` is the value from ``cluster.influx_bucket``.  It beats the
    platform ConfigMap because it is this testbed's explicit statement, and it
    is never taken from the cluster: the install only knows its admin default.
    """
    env_hit = {key: os.environ.get(var) for key, var in ENV.items()}
    if all(env_hit.values()):
        return InfluxEndpoint(
            url=env_hit["url"],  # type: ignore[arg-type]
            org=env_hit["org"],  # type: ignore[arg-type]
            bucket=env_hit["bucket"],  # type: ignore[arg-type]
            token=env_hit["token"],  # type: ignore[arg-type]
            source="env",
        )

    endpoint = _from_platform_configmap(sh)
    if endpoint and not bucket:
        return endpoint

    endpoint = _from_cluster(sh, bucket=bucket or _cm_bucket(endpoint))
    if endpoint:
        return endpoint

    raise ConfigError(
        "cannot resolve the InfluxDB endpoint. Tried, in order:\n"
        f"  1. environment variables {', '.join(ENV.values())}\n"
        "  2. cluster.influx_bucket in the testbed config\n"
        f"  3. ConfigMap {PLATFORM_NAMESPACE}/{PLATFORM_CM} (platform installer contract)\n"
        f"  4. the InfluxDB in namespace {DEFAULT_NAMESPACE!r} "
        f"(StatefulSet {DEFAULT_STATEFULSET!r}, Secret {DEFAULT_SECRET!r})\n"
        "Deploy InfluxDB first, or set the four KA6G_INFLUX_* variables."
    )


def _cm_bucket(endpoint: InfluxEndpoint | None) -> str | None:
    """The platform ConfigMap's bucket, when the config did not state one."""
    return endpoint.bucket if endpoint else None


def _from_platform_configmap(sh: Runner) -> InfluxEndpoint | None:
    stdout = _kubectl_get(
        sh, "configmap", PLATFORM_CM, PLATFORM_NAMESPACE, output="jsonpath={.data}"
    )
    if not stdout:
        return None
    import json

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:  # pragma: no cover - defensive
        return None
    try:
        return InfluxEndpoint(
            url=data["influx.url"],
            org=data["influx.org"],
            bucket=data["influx.bucket"],
            token=data["influx.token"],
            source=f"configmap {PLATFORM_NAMESPACE}/{PLATFORM_CM}",
        )
    except KeyError:  # pragma: no cover - contract not published yet
        return None


def _from_cluster(sh: Runner, *, bucket: str | None = None) -> InfluxEndpoint | None:
    service = sh.capture(
        [
            "kubectl",
            "-n",
            DEFAULT_NAMESPACE,
            "get",
            "service",
            DEFAULT_SERVICE,
            "-o",
            "jsonpath={.spec.clusterIP}",
        ],
        check=False,
    )
    if not service:
        return None

    token_raw = sh.capture(
        [
            "kubectl",
            "-n",
            DEFAULT_NAMESPACE,
            "get",
            "secret",
            DEFAULT_SECRET,
            "-o",
            f"jsonpath={{.data.{DEFAULT_TOKEN_KEY}}}",
        ],
        check=False,
    )
    if not token_raw:  # pragma: no cover - depends on the install
        return None
    try:
        token = base64.b64decode(token_raw).decode()
    except Exception:  # pragma: no cover - defensive
        return None

    org = _org_from_values(sh)
    return InfluxEndpoint(
        url=f"http://{service}:{DEFAULT_PORT}",
        org=org,
        bucket=bucket or DEFAULT_BUCKET,
        token=token,
        source=f"cluster {DEFAULT_NAMESPACE}/{DEFAULT_SERVICE}",
    )


def _org_from_values(sh: Runner) -> str:
    """The organisation from the release values, with a sane fallback.

    Only the org is read.  The bucket is deliberately NOT taken from
    ``adminUser.bucket``: that is the admin account's default bucket (a bucket
    called ``default`` on this testbed), while the xApps write to
    :data:`DEFAULT_BUCKET`.  Reading it pointed every KPM indication at the
    wrong bucket, and because that bucket exists the writes still succeeded, so
    nothing reported an error.
    """
    import yaml

    raw = sh.capture(
        ["helm", "-n", DEFAULT_NAMESPACE, "get", "values", DEFAULT_STATEFULSET, "-o", "yaml"],
        check=False,
    )
    org = "lasse"
    if not raw:
        return org
    try:
        values = yaml.safe_load(raw) or {}
    except yaml.YAMLError:  # pragma: no cover - defensive
        return org
    return (values.get("adminUser") or {}).get("organization") or org


def _kubectl_get(sh: Runner, kind: str, name: str, namespace: str, *, output: str) -> str:
    return sh.capture(
        ["kubectl", "-n", namespace, "get", kind, name, "-o", output], check=False
    )
