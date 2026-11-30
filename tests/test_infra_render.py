"""`infra/render/*`: what the inventory and the values files must contain.

The load-bearing test renders ``infra/clusters/ka6g-live.yaml`` -- the
description of a running cluster -- and holds the inventory against the
description itself: every declared node at its declared address, the groups
derived from the declared roles, and the settings the description states.  No
expected copy of the inventory is kept under ``tests/``: the cluster config is
the only place site data lives, so there is nothing here that can drift from it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from infra import config
from infra.config import Infra
from infra.errors import RenderError
from infra.render import render_all, vllm

CLUSTERS = Path(__file__).parent.parent / "infra" / "clusters"


def load(name: str) -> Infra:
    return config.load(CLUSTERS / f"{name}.yaml")


@pytest.fixture(scope="module")
def live() -> Infra:
    return load("ka6g-live")


@pytest.fixture(scope="module")
def lab() -> Infra:
    return load("ka6g-lab")


# --------------------------------------------------------------------------- #
# The inventory must be what the cluster description says
# --------------------------------------------------------------------------- #


def _group(hosts: dict, name: str) -> set[str]:
    return set(hosts["all"]["children"][name]["hosts"] or {})


def test_inventory_follows_the_cluster_description(live: Infra) -> None:
    hosts = render_all(live).inventory["hosts.yaml"]

    assert set(hosts["all"]["hosts"]) == set(live.nodes), "node set changed"
    for name, node in live.nodes.items():
        entry = hosts["all"]["hosts"][name]
        assert entry["ansible_host"] == node.address, name
        assert entry["ip"] == node.address, name
        assert entry["access_ip"] == node.address, name

    assert _group(hosts, "kube_control_plane") == {
        n.name for n in live.nodes.values() if n.has("control_plane")
    }
    assert _group(hosts, "kube_node") == {
        n.name for n in live.nodes.values() if n.has("worker")
    }
    assert _group(hosts, "etcd") == {
        n.name for n in live.nodes.values() if n.has("etcd")
    }


def test_inventory_carries_the_stated_version_and_ssh_user(live: Infra) -> None:
    rendered = render_all(live).inventory
    assert (
        rendered["group_vars/k8s_cluster/k8s-cluster.yml"]["kube_version"]
        == live.cluster.kube_version
    )
    for name, entry in rendered["hosts.yaml"]["all"]["hosts"].items():
        assert entry["ansible_user"] == live.ssh.user, name


# --------------------------------------------------------------------------- #
# Cluster identity in the generated inventory
# --------------------------------------------------------------------------- #


def test_lab_inventory_places_the_registry_on_a_nodeport(lab: Infra) -> None:
    addons = render_all(lab).inventory["group_vars/k8s_cluster/addons.yml"]
    assert addons["registry_service_type"] == "NodePort"
    # Must be a string: kubespray checks `registry_service_nodeport | length`.
    assert addons["registry_service_nodeport"] == "32000"
    assert isinstance(addons["registry_service_nodeport"], str)
    assert addons["registry_storage_class"] == "local-path"


def test_lab_inventory_allows_the_insecure_registry_for_containerd(lab: Infra) -> None:
    all_yml = render_all(lab).inventory["group_vars/all/all.yml"]
    mirrors = {entry["prefix"]: entry for entry in all_yml["containerd_registries_mirrors"]}
    assert "docker.io" in mirrors
    endpoint = f"{lab.cluster.api_address}:{lab.cluster.registry.node_port}"
    assert mirrors[endpoint]["mirrors"][0]["host"] == f"http://{endpoint}"
    assert mirrors[endpoint]["mirrors"][0]["skip_verify"] is True


def test_lab_inventory_puts_the_ovn_central_on_the_control_plane(lab: Infra) -> None:
    ovn = render_all(lab).inventory["group_vars/k8s_cluster/k8s-net-kube-ovn.yml"]
    assert ovn["kube_ovn_central_deploy_node"] == lab.control_plane.name


def test_lab_inventory_carries_the_ssh_settings(lab: Infra) -> None:
    hosts = render_all(lab).inventory["hosts.yaml"]
    entry = hosts["all"]["hosts"][lab.control_plane.name]
    assert entry["ansible_user"] == lab.ssh.user
    assert entry["ansible_password"] == lab.ssh.password
    assert entry["ansible_become_password"] == lab.ssh.become_password


def test_anonymous_auth_is_rendered_from_the_config(lab: Infra, live: Infra) -> None:
    for infra in (lab, live):
        k8s_cluster = render_all(infra).inventory["group_vars/k8s_cluster/k8s-cluster.yml"]
        assert k8s_cluster["kube_api_anonymous_auth"] is True


# --------------------------------------------------------------------------- #
# Placement
# --------------------------------------------------------------------------- #


def test_placement_document(lab: Infra) -> None:
    desired = render_all(lab).generated["placement/desired.json"]
    near = desired["components"]["near_rt_ric"]
    node = lab.components.near_rt_ric.nodes[0]
    assert near["label"] == "ka6g.io/near-rt-ric"
    assert near["nodes"] == [node]
    assert "ricplt" in near["namespaces"]
    assert desired["extraNodeLabels"][node] == {"local-storage": "enable"}


def test_placement_lists_every_node_of_a_component() -> None:
    doc = yaml.safe_load((CLUSTERS / "ka6g-lab.yaml").read_text(encoding="utf-8"))
    workers = [
        name for name, node in doc["nodes"].items() if "worker" in node["roles"]
    ]
    doc["components"]["near_rt_ric"]["nodes"] = workers
    desired = render_all(config.parse(doc)).generated["placement/desired.json"]
    assert desired["components"]["near_rt_ric"]["nodes"] == workers


def test_node_selector_uses_the_component_label(lab: Infra) -> None:
    from infra.render.placement import node_selector

    assert node_selector(lab, "chartmuseum") == {"ka6g.io/chartmuseum": "true"}
    assert node_selector(lab, "vllm") == {}  # not a placed component


# --------------------------------------------------------------------------- #
# Addons
# --------------------------------------------------------------------------- #


def test_chartmuseum_manifest(lab: Infra) -> None:
    docs = render_all(lab).generated["chartmuseum/manifest.yaml"]
    kinds = [doc["kind"] for doc in docs]
    assert kinds == ["Namespace", "PersistentVolumeClaim", "Deployment", "Service"]

    deployment = docs[2]
    assert deployment["spec"]["template"]["spec"]["nodeSelector"] == {
        "ka6g.io/chartmuseum": "true"
    }
    # A ReadWriteOnce volume plus a rolling update deadlocks the rollout.
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    assert docs[3]["spec"]["ports"][0]["nodePort"] == 32085


def test_mcp_values(lab: Infra) -> None:
    values = render_all(lab).generated["mcp-server/values.yaml"]
    assert values["ingress"] == {"enabled": False}
    assert values["config"]["read_only"] is True
    assert values["config"]["toolsets"] == ["core"]
    assert values["service"]["type"] == "NodePort"
    assert values["service"]["nodePort"] == 32088
    assert values["nodeSelector"] == {"ka6g.io/mcp-server": "true"}


def test_influx_values_and_platform_contract(lab: Infra) -> None:
    rendered = render_all(lab).generated
    values = rendered["influxdb/values.yaml"]
    influx = lab.components.influxdb
    assert values["service"]["nodePort"] == influx.node_port
    assert values["adminUser"]["organization"] == influx.org
    # The metrics buckets are created by the installer, not by the chart:
    # `initScripts` run before the server binds 8086 and crash the pod, and
    # `adminUser.bucket` is the admin account's default bucket, not the metrics one.
    assert values["adminUser"]["bucket"] == "default"
    assert "initScripts" not in values

    platform = rendered["platform/ka6g-platform.yaml"]
    data = platform[1]["data"]
    assert data["influx.url"] == f"http://{lab.cluster.api_address}:{influx.node_port}"
    assert data["influx.bucket"] == "ran_metrics"
    assert data["influx.token"] == influx.token


# --------------------------------------------------------------------------- #
# vLLM
# --------------------------------------------------------------------------- #


def vllm_document() -> dict:
    doc = yaml.safe_load((CLUSTERS / "ka6g-lab.yaml").read_text(encoding="utf-8"))
    doc["components"]["vllm"] = [
        {
            "name": "qwen3",
            "nodes": ["gpu1"],
            "model_id": "Qwen/Qwen3-14B-AWQ",
            "served_model_name": "qwen3-14b-awq",
            "quantization": "awq",
            "max_model_len": 32768,
            "gpu_model": "NVIDIA-RTX-A5000",
            "node_port": 32090,
        }
    ]
    doc["nodes"]["gpu1"] = {"address": "192.0.2.40", "roles": ["worker"], "gpu": True}
    doc["components"]["gpu_operator"] = {"enabled": True}
    return doc


def test_vllm_values() -> None:
    infra = config.parse(vllm_document())
    rendered = render_all(infra).generated
    values = rendered["vllm/qwen3/values.yaml"]

    assert values["gpuModels"] == ["NVIDIA-RTX-A5000"]
    assert values["nodeSelector"] == {"ka6g.io/vllm-qwen3": "true"}
    assert values["deploymentStrategy"] == {"type": "Recreate"}
    command = values["image"]["command"]
    assert command[:3] == ["vllm", "serve", "/data/model"]
    assert "--served-model-name" in command and "qwen3-14b-awq" in command
    assert "--quantization" in command and "awq" in command
    assert "--max-model-len" in command and "32768" in command
    assert values["extraInit"]["modelDownload"]["huggingface"]["modelId"] == "Qwen/Qwen3-14B-AWQ"
    assert values["extraInit"]["pvcStorage"] == "70Gi"

    service = rendered["vllm/qwen3/service.yaml"]
    assert service["metadata"]["namespace"] == "vllm-qwen3"
    assert service["spec"]["ports"][0]["nodePort"] == 32090


def test_two_instances_get_two_namespaces() -> None:
    doc = vllm_document()
    doc["components"]["vllm"].append(
        {"name": "second", "nodes": ["gpu1"], "gpu_model": "NVIDIA-RTX-A5000"}
    )
    infra = config.parse(doc)
    rendered = render_all(infra).generated
    assert "vllm/qwen3/values.yaml" in rendered
    assert "vllm/second/values.yaml" in rendered
    assert rendered["vllm/second/values.yaml"]["nodeSelector"] == {
        "ka6g.io/vllm-second": "true"
    }


def test_vllm_gpu_model_can_be_resolved_at_apply_time() -> None:
    doc = vllm_document()
    del doc["components"]["vllm"][0]["gpu_model"]
    infra = config.parse(doc)
    rendered = render_all(infra, gpu_models={"qwen3": "NVIDIA-A100"}).generated
    assert rendered["vllm/qwen3/values.yaml"]["gpuModels"] == ["NVIDIA-A100"]


def test_vllm_offline_without_a_gpu_model_is_an_error() -> None:
    doc = vllm_document()
    del doc["components"]["vllm"][0]["gpu_model"]
    infra = config.parse(doc)
    with pytest.raises(RenderError) as excinfo:
        vllm.render(infra, infra.components.vllm[0], gpu_model=None)
    assert "gpu_model: required" in str(excinfo.value)


def test_replicas_switch_the_strategy() -> None:
    doc = vllm_document()
    doc["components"]["vllm"][0]["replicas"] = 2
    infra = config.parse(doc)
    values = render_all(infra).generated["vllm/qwen3/values.yaml"]
    assert values["deploymentStrategy"] == {"type": "RollingUpdate"}
    assert values["replicaCount"] == 2
