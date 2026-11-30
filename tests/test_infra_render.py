"""`infra/render/*`: what the inventory and the values files must contain.

The first test is the important one: rendering ``infra/clusters/ka6g-live.yaml``
must reproduce every setting of the inventory the running cluster was built from
(the snapshot in ``tests/data/infra/ka6g-live/``).  Regeneration is allowed to
*add* keys; it must never change one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from infra import config
from infra.config import Infra
from infra.errors import RenderError
from infra.render import render_all, vllm

GOLDEN = Path(__file__).parent / "data" / "infra" / "ka6g-live"
CLUSTERS = Path(__file__).parent.parent / "infra" / "clusters"

#: rendered path -> golden file name
GOLDEN_FILES = {
    "hosts.yaml": "hosts.yaml",
    "group_vars/all/all.yml": "all--all.yml",
    "group_vars/all/etcd.yml": "all--etcd.yml",
    "group_vars/k8s_cluster/k8s-cluster.yml": "k8s_cluster--k8s-cluster.yml",
    "group_vars/k8s_cluster/kube_control_plane.yml": "k8s_cluster--kube_control_plane.yml",
    "group_vars/k8s_cluster/k8s-net-kube-ovn.yml": "k8s_cluster--k8s-net-kube-ovn.yml",
    "group_vars/k8s_cluster/addons.yml": "k8s_cluster--addons.yml",
}


def load(name: str) -> Infra:
    return config.load(CLUSTERS / f"{name}.yaml")


@pytest.fixture(scope="module")
def live() -> Infra:
    return load("ka6g-live")


@pytest.fixture(scope="module")
def lab() -> Infra:
    return load("ka6g-lab")


# --------------------------------------------------------------------------- #
# The live inventory must be reproducible
# --------------------------------------------------------------------------- #


def test_live_inventory_is_reproduced(live: Infra) -> None:
    rendered = render_all(live).inventory

    for path, golden_name in GOLDEN_FILES.items():
        golden = yaml.safe_load((GOLDEN / golden_name).read_text(encoding="utf-8"))
        assert path in rendered, f"{path} is not rendered"

        if path == "hosts.yaml":
            _assert_hosts(golden, rendered[path])
            continue

        for key, value in golden.items():
            assert key in rendered[path], f"{path}: {key} disappeared"
            assert rendered[path][key] == value, (
                f"{path}.{key}: rendered {rendered[path][key]!r} but the live "
                f"cluster runs {value!r}"
            )


def _assert_hosts(golden: dict, rendered: dict) -> None:
    golden_hosts = golden["all"]["hosts"]
    rendered_hosts = rendered["all"]["hosts"]
    assert set(rendered_hosts) == set(golden_hosts), "node set changed"

    for name, variables in golden_hosts.items():
        for key in ("ansible_host", "ip", "access_ip"):
            assert rendered_hosts[name][key] == variables[key], f"{name}.{key}"

    for group in ("kube_control_plane", "kube_node", "etcd"):
        expected = set(golden["all"]["children"][group]["hosts"] or {})
        actual = set(rendered["all"]["children"][group]["hosts"] or {})
        assert actual == expected, f"group {group}: {actual} != {expected}"


def test_live_inventory_pins_the_version(live: Infra) -> None:
    rendered = render_all(live).inventory
    assert rendered["group_vars/k8s_cluster/k8s-cluster.yml"]["kube_version"] == "1.35.1"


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
    assert mirrors["10.10.61.235:32000"]["mirrors"][0]["host"] == "http://10.10.61.235:32000"
    assert mirrors["10.10.61.235:32000"]["mirrors"][0]["skip_verify"] is True


def test_lab_inventory_puts_the_ovn_central_on_the_control_plane(lab: Infra) -> None:
    ovn = render_all(lab).inventory["group_vars/k8s_cluster/k8s-net-kube-ovn.yml"]
    assert ovn["kube_ovn_central_deploy_node"] == "ka6g-lab-cp1"


def test_lab_inventory_carries_the_ssh_settings(lab: Infra) -> None:
    hosts = render_all(lab).inventory["hosts.yaml"]
    entry = hosts["all"]["hosts"]["ka6g-lab-cp1"]
    assert entry["ansible_user"] == "k8s-admin"
    assert entry["ansible_password"] == "lasse"
    assert entry["ansible_become_password"] == "lasse"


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
    assert near["label"] == "ka6g.io/near-rt-ric"
    assert near["nodes"] == ["ka6g-lab-wk2"]
    assert "ricplt" in near["namespaces"]
    assert desired["extraNodeLabels"]["ka6g-lab-wk2"] == {"local-storage": "enable"}


def test_placement_lists_every_node_of_a_component() -> None:
    doc = yaml.safe_load((CLUSTERS / "ka6g-lab.yaml").read_text(encoding="utf-8"))
    doc["components"]["near_rt_ric"]["nodes"] = ["ka6g-lab-wk1", "ka6g-lab-wk2"]
    desired = render_all(config.parse(doc)).generated["placement/desired.json"]
    assert desired["components"]["near_rt_ric"]["nodes"] == [
        "ka6g-lab-wk1",
        "ka6g-lab-wk2",
    ]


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
    assert values["service"]["nodePort"] == 32086
    assert values["adminUser"]["organization"] == "lasse"
    # The metrics buckets are created by the installer, not by the chart:
    # `initScripts` run before the server binds 8086 and crash the pod, and
    # `adminUser.bucket` is the admin account's default bucket, not the metrics one.
    assert values["adminUser"]["bucket"] == "default"
    assert "initScripts" not in values

    platform = rendered["platform/ka6g-platform.yaml"]
    data = platform[1]["data"]
    assert data["influx.url"] == "http://10.10.61.235:32086"
    assert data["influx.bucket"] == "ran_metrics"
    assert data["influx.token"] == "super-secret-auth-token"


# --------------------------------------------------------------------------- #
# vLLM
# --------------------------------------------------------------------------- #


def vllm_document() -> dict:
    doc = yaml.safe_load((CLUSTERS / "ka6g-lab.yaml").read_text(encoding="utf-8"))
    doc["components"]["vllm"] = [
        {
            "name": "qwen3",
            "nodes": ["ka6g-lab-gpu1"],
            "model_id": "Qwen/Qwen3-14B-AWQ",
            "served_model_name": "qwen3-14b-awq",
            "quantization": "awq",
            "max_model_len": 32768,
            "gpu_model": "NVIDIA-RTX-A5000",
            "node_port": 32090,
        }
    ]
    doc["nodes"]["ka6g-lab-gpu1"] = {"address": "10.10.61.240", "roles": ["worker"], "gpu": True}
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
        {"name": "second", "nodes": ["ka6g-lab-gpu1"], "gpu_model": "NVIDIA-RTX-A5000"}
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
