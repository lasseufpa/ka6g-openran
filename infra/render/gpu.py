"""NVIDIA GPU operator values.

Nothing in this repository installed the operator before; the live cluster's GPU
labels and `nvidia` RuntimeClass came from somewhere else.  The vLLM chart
depends on both (it hardcodes `runtimeClassName: nvidia` and schedules on
`nvidia.com/gpu.product`), so the operator is a prerequisite of any vLLM
instance and the installer enables it automatically in that case.

It takes no placement: the operator is a set of DaemonSets that must reach every
node, and it already tolerates the standard control-plane taints.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra

CHART = "nvidia/gpu-operator"
REPO = "https://helm.ngc.nvidia.com/nvidia"
RELEASE = "gpu-operator"
NAMESPACE = "gpu-operator"


def render(infra: Infra) -> dict[str, Any]:
    """Driver compiled/installed as a container, plus toolkit and NFD.

    `driver.enabled` is what makes this work on vanilla Ubuntu VMs: the nodes
    have no NVIDIA driver, and installing one by hand on each machine defeats
    the point of an installer.
    """
    return {
        "driver": {"enabled": True},
        "toolkit": {"enabled": True},
        "nfd": {"enabled": True},
        "operator": {"defaultRuntime": "containerd"},
        "dcgmExporter": {"enabled": False},
    }


def chart_version(infra: Infra) -> str | None:
    """The release to pin, if the config states one (passed with --version)."""
    return infra.components.gpu_operator.version


def node_label(instance) -> str:
    """The label a vLLM instance is placed on (its own, per instance)."""
    return instance.label
