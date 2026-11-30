"""The InfluxDB bucket the xApps write to is stated, never guessed.

Why this file exists: the resolver used to read `adminUser.bucket` from the
influxdb2 Helm values.  That is the admin account's *default* bucket (a bucket
called `default` on this testbed), not the metrics bucket the xApps, their charts
and the initScripts all use (`ran_metrics`).  Because the wrong bucket existed,
the writes succeeded and nothing reported an error: 53 581 KPM points landed in
`default` while `ran_metrics` stayed empty.  These tests pin the value to the
config and make the old behaviour a failure.
"""

from __future__ import annotations

import pytest

from runner import config, observability
from tests.conftest import reference_config


class _Stub:
    """A Runner that answers the reads `resolve` makes against a live cluster."""

    def __init__(self, *, values: str | None = None, cm: str | None = None) -> None:
        self.values = values
        self.cm = cm
        self.calls: list[list[str]] = []

    def capture(self, argv, **kwargs):  # noqa: ANN001 - tiny test double
        self.calls.append(list(argv))
        cmd = " ".join(argv)
        if "configmap" in cmd:
            return self.cm or ""
        if "get values" in cmd:
            return self.values or ""
        if "service" in cmd:
            return "10.233.34.146"
        if "secret" in cmd:
            import base64

            return base64.b64encode(b"tok").decode()
        return ""


INFLUX_VALUES = """
adminUser:
  organization: "example-org"
  bucket: "default"
  token: "influxdbtoken"
"""


def test_the_config_default_is_the_metrics_bucket() -> None:
    assert config.parse(reference_config()).cluster.influx_bucket == "ran_metrics"


def test_the_config_states_the_bucket() -> None:
    cfg = reference_config()
    cfg["cluster"]["influx_bucket"] = "other"

    assert config.parse(cfg).cluster.influx_bucket == "other"


def test_the_admin_bucket_in_the_helm_values_is_not_used() -> None:
    """The regression: `adminUser.bucket: default` must not become INFLUX_BUCKET."""
    endpoint = observability.resolve(
        _Stub(values=INFLUX_VALUES), bucket="ran_metrics"
    )

    assert endpoint.bucket == "ran_metrics"
    assert endpoint.as_env()["INFLUX_BUCKET"] == "ran_metrics"


def test_without_a_stated_bucket_the_documented_default_is_used() -> None:
    endpoint = observability.resolve(_Stub(values=INFLUX_VALUES))

    assert endpoint.bucket == observability.DEFAULT_BUCKET == "ran_metrics"


def test_the_org_still_comes_from_the_release_values() -> None:
    endpoint = observability.resolve(_Stub(values=INFLUX_VALUES), bucket="ran_metrics")

    assert endpoint.org == "example-org"


def test_the_environment_override_still_wins(monkeypatch) -> None:
    monkeypatch.setenv("KA6G_INFLUX_URL", "http://env:8086")
    monkeypatch.setenv("KA6G_INFLUX_ORG", "envorg")
    monkeypatch.setenv("KA6G_INFLUX_BUCKET", "envbucket")
    monkeypatch.setenv("KA6G_INFLUX_TOKEN", "envtok")

    endpoint = observability.resolve(_Stub(values=INFLUX_VALUES), bucket="ran_metrics")

    assert endpoint.bucket == "envbucket"
    assert endpoint.source == "env"


def test_the_platform_configmap_is_used_when_the_config_says_nothing() -> None:
    cm = (
        '{"influx.url": "http://cm:8086", "influx.org": "cmorg", '
        '"influx.bucket": "cmbucket", "influx.token": "cmtok"}'
    )
    endpoint = observability.resolve(_Stub(cm=cm))

    assert endpoint.bucket == "cmbucket"
    assert endpoint.source.startswith("configmap")


def test_the_config_bucket_wins_over_the_platform_configmap() -> None:
    cm = (
        '{"influx.url": "http://cm:8086", "influx.org": "cmorg", '
        '"influx.bucket": "cmbucket", "influx.token": "cmtok"}'
    )
    stub = _Stub(values=INFLUX_VALUES, cm=cm)
    endpoint = observability.resolve(stub, bucket="ran_metrics")

    assert endpoint.bucket == "ran_metrics"
    # The url/token still come from somewhere real: the cluster (the CM is only
    # consulted for the bucket when the config is silent).
    assert endpoint.url == "http://10.233.34.146:8086"


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_bucket_is_rejected(value) -> None:
    cfg = reference_config()
    cfg["cluster"]["influx_bucket"] = value

    with pytest.raises(config.ConfigError):
        config.parse(cfg)
