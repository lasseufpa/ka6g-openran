"""`infra/config.py`: the schema and its cross-section rules.

Same shape as ``tests/test_addressing.py``: a valid base document that each test
mutates by one key, and message-substring assertions (the message is part of the
contract -- it is what the user sees).
"""

from __future__ import annotations

import copy

import pytest

from infra import config


def base(**overrides) -> dict:
    doc = {
        "cluster": {
            "name": "lab",
            "kube_version": "1.35.1",
            "api_address": "10.0.0.10",
        },
        "ssh": {"user": "k8s-admin", "password": "secret"},
        "nodes": {
            "cp1": {"address": "10.0.0.10", "roles": ["control_plane", "etcd", "worker"]},
            "wk1": {"address": "10.0.0.11", "roles": ["worker"]},
            "gpu1": {"address": "10.0.0.12", "roles": ["worker"], "gpu": True},
        },
        "components": {
            "chartmuseum": {"enabled": True, "nodes": ["wk1"]},
            "near_rt_ric": {"enabled": True, "nodes": ["wk1"]},
        },
    }
    for path, value in overrides.items():
        section, _, key = path.partition("__")
        if key:
            doc[section][key] = value
        else:
            doc[section] = value
    return doc


def errors(doc: dict) -> str:
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(doc)
    return str(excinfo.value)


# --------------------------------------------------------------------------- #
# Happy path
# --------------------------------------------------------------------------- #


def test_minimal_document_parses() -> None:
    infra = config.parse(base())
    assert infra.cluster.name == "lab"
    assert infra.cluster.api_address == "10.0.0.10"
    assert infra.control_plane.name == "cp1"
    assert [node.name for node in infra.workers] == ["cp1", "wk1", "gpu1"]
    assert [node.name for node in infra.gpu_nodes] == ["gpu1"]
    assert infra.registry_endpoint == "10.0.0.10:32000"
    assert infra.chartmuseum_endpoint == "http://10.0.0.10:32085"
    assert infra.components.near_rt_ric.nodes == ("wk1",)
    assert infra.placement_label("near_rt_ric") == "ka6g.io/near-rt-ric"


def test_defaults_are_the_live_settings() -> None:
    infra = config.parse(base())
    assert infra.cluster.registry.node_port == 32000
    assert infra.cluster.registry.storage_class == "local-path"
    assert infra.kubernetes.network_plugin == "kube-ovn"
    assert infra.kubernetes.service_cidr == "10.233.0.0/18"
    assert infra.kubernetes.anonymous_auth is True
    assert infra.kubernetes.sysctl == {"fs.inotify.max_user_instances": 1024}
    assert infra.components.influxdb.buckets == ("ran_metrics", "devices_ports")
    assert infra.components.chartmuseum.node_port == 32085


def test_inventory_dir_defaults_to_the_cluster_name() -> None:
    infra = config.parse(base())
    assert infra.cluster.inventory_dir == config.REPO / "k8s" / "inventory" / "lab"


def test_relative_inventory_dir_is_repo_relative() -> None:
    doc = base()
    doc["cluster"]["inventory_dir"] = "k8s/inventory/custom"
    infra = config.parse(doc)
    assert infra.cluster.inventory_dir == config.REPO / "k8s" / "inventory" / "custom"


def test_multi_node_placement_keeps_declaration_order() -> None:
    doc = base()
    doc["components"]["near_rt_ric"]["nodes"] = ["wk1", "gpu1"]
    infra = config.parse(doc)
    assert infra.components.near_rt_ric.nodes == ("wk1", "gpu1")


def test_warnings_are_collected_not_raised() -> None:
    doc = base()
    doc["components"]["near_rt_ric"]["nodes"] = []
    infra = config.parse(doc)
    assert any("near_rt_ric" in warning and "scheduler" in warning for warning in infra.warnings)


# --------------------------------------------------------------------------- #
# Schema errors
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "section, key, expected",
    [
        ("config", "extra", "unknown key"),
        ("cluster", "unknown", "unknown key"),
        ("ssh", "unknown", "unknown key"),
        ("components", "unknown", "unknown key"),
    ],
)
def test_unknown_keys_are_refused(section: str, key: str, expected: str) -> None:
    doc = base()
    target = doc if section == "config" else doc[section]
    target[key] = 1
    assert expected in errors(doc)


def test_missing_config_is_reported_by_load(tmp_path) -> None:
    with pytest.raises(config.ConfigError) as excinfo:
        config.load(tmp_path / "nope.yaml")
    assert "not found" in str(excinfo.value)


def test_required_keys() -> None:
    doc = base()
    del doc["nodes"]["cp1"]["address"]
    assert "nodes.cp1.address" in errors(doc)


def test_component_enabled_is_required_to_be_a_bool() -> None:
    doc = base()
    doc["components"]["chartmuseum"]["enabled"] = "yes"
    assert "expected true/false" in errors(doc)


def test_node_names_must_be_dns_labels() -> None:
    doc = base()
    doc["nodes"]["CP_1"] = {"address": "10.0.0.99", "roles": ["worker"]}
    assert "DNS label" in errors(doc)


def test_node_address_must_be_ipv4() -> None:
    doc = base()
    doc["nodes"]["cp1"]["address"] = "cp1.example"
    assert "IPv4" in errors(doc)


def test_roles_are_validated() -> None:
    doc = base()
    doc["nodes"]["wk1"]["roles"] = ["worker", "printer"]
    assert "'printer' is not a role" in errors(doc)


def test_ssh_password_and_key_are_exclusive() -> None:
    doc = base()
    doc["ssh"]["private_key"] = "/tmp/id"
    assert "not both" in errors(doc)


def test_cidr_is_validated() -> None:
    doc = base()
    doc["kubernetes"] = {"service_cidr": "not-a-cidr"}
    assert "CIDR" in errors(doc)


def test_unsupported_cni_is_refused() -> None:
    doc = base()
    doc["kubernetes"] = {"network_plugin": "calico"}
    assert "not supported" in errors(doc)


def test_anonymous_auth_cannot_be_disabled() -> None:
    """kubespray's readiness probes need an unauthenticated 200 on /healthz."""
    doc = base()
    doc["kubernetes"] = {"anonymous_auth": False}
    message = errors(doc)
    assert "must be true" in message
    assert "healthz" in message


# --------------------------------------------------------------------------- #
# Cross-section rules
# --------------------------------------------------------------------------- #


def test_exactly_one_control_plane() -> None:
    doc = base()
    doc["nodes"]["wk1"]["roles"] = ["control_plane", "etcd", "worker"]
    assert "exactly one node must declare the control_plane role" in errors(doc)


def test_at_least_one_worker() -> None:
    doc = base()
    doc["nodes"]["cp1"]["roles"] = ["control_plane", "etcd"]
    for name in ("wk1", "gpu1"):
        doc["nodes"][name]["roles"] = ["etcd"]
    assert "at least one node must declare the worker role" in errors(doc)


def test_placement_must_reference_declared_nodes() -> None:
    doc = base()
    doc["components"]["near_rt_ric"]["nodes"] = ["wk9"]
    assert "unknown node 'wk9'" in errors(doc)


def test_rics_require_chartmuseum() -> None:
    doc = base()
    doc["components"]["chartmuseum"]["enabled"] = False
    assert "requires components.chartmuseum" in errors(doc)


def test_vllm_requires_a_gpu_node() -> None:
    doc = base()
    doc["components"]["vllm"] = [{"name": "m1", "nodes": ["wk1"]}]
    assert "is not marked gpu: true" in errors(doc)


def test_vllm_enables_the_gpu_operator_implicitly() -> None:
    doc = base()
    doc["components"]["vllm"] = [
        {"name": "m1", "nodes": ["gpu1"], "gpu_model": "NVIDIA-RTX-A5000"}
    ]
    infra = config.parse(doc)
    assert infra.components.gpu_operator.enabled is True


def test_vllm_with_operator_disabled_is_refused() -> None:
    doc = base()
    doc["components"]["vllm"] = [{"name": "m1", "nodes": ["gpu1"]}]
    doc["components"]["gpu_operator"] = {"enabled": False}
    assert "must be true when components.vllm is not empty" in errors(doc)


def test_vllm_requires_at_least_one_node() -> None:
    doc = base()
    doc["components"]["vllm"] = [{"name": "m1", "nodes": []}]
    assert "at least one GPU node is required" in errors(doc)


def test_vllm_names_are_unique() -> None:
    doc = base()
    doc["components"]["vllm"] = [
        {"name": "m1", "nodes": ["gpu1"]},
        {"name": "m1", "nodes": ["gpu1"]},
    ]
    assert "duplicate instance name" in errors(doc)


def test_vllm_namespace_is_derived() -> None:
    doc = base()
    doc["components"]["vllm"] = [{"name": "qwen3", "nodes": ["gpu1"]}]
    infra = config.parse(doc)
    assert infra.components.vllm[0].namespace == "vllm-qwen3"
    assert infra.components.vllm[0].label == "ka6g.io/vllm-qwen3"


def test_two_vllm_instances_are_independent() -> None:
    doc = base()
    doc["components"]["vllm"] = [
        {"name": "a", "nodes": ["gpu1"], "node_port": 32090},
        {"name": "b", "nodes": ["gpu1"], "node_port": 32091},
    ]
    infra = config.parse(doc)
    assert [i.node_port for i in infra.components.vllm] == [32090, 32091]


# --------------------------------------------------------------------------- #
# Ports and versions
# --------------------------------------------------------------------------- #


def test_node_port_collision() -> None:
    doc = base()
    doc["components"]["mcp_server"] = {"enabled": True, "node_port": 32000}
    assert "already used by cluster.registry" in errors(doc)


def test_node_port_out_of_range() -> None:
    doc = base()
    doc["components"]["chartmuseum"]["node_port"] = 8080
    assert "outside the NodePort range" in errors(doc)


def test_unsupported_kube_version() -> None:
    doc = base()
    doc["cluster"]["kube_version"] = "1.21.0"
    assert "not installable by the pinned kubespray" in errors(doc)


def test_kube_version_must_be_stated() -> None:
    doc = base()
    del doc["cluster"]["kube_version"]
    assert "cluster.kube_version" in errors(doc)


def test_all_errors_are_reported_together() -> None:
    doc = base()
    doc["components"]["near_rt_ric"]["nodes"] = ["wk9"]
    doc["components"]["mcp_server"] = {"enabled": True, "node_port": 32000}
    message = errors(doc)
    assert "wk9" in message and "32000" in message


def test_protected_flag() -> None:
    doc = base()
    doc["cluster"]["protected"] = True
    assert config.parse(doc).cluster.protected is True


def test_original_document_is_not_mutated() -> None:
    doc = base()
    before = copy.deepcopy(doc)
    config.parse(doc)
    assert doc == before
