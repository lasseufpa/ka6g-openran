"""vLLM instance values.

Three constraints come from the chart itself and shape everything here:

1. The Deployment's `selector.matchLabels` and its pod labels are **hardcoded**
   to `environment: test` / `release: test`, so two releases in one namespace
   would fight over each other's pods.  Each instance therefore gets its own
   namespace, and that is why more than one vLLM is expressible at all.
2. `runtimeClassName: nvidia` is hardcoded (emitted only when a GPU is requested
   in both requests and limits), so the GPU operator is a precondition.
3. Node affinity is always added on `nvidia.com/gpu.product` with the values from
   `gpuModels`, and an empty list matches nothing -- the pod would sit Pending
   forever.  So `gpuModels` must be filled: from the config when stated, or from
   the live node label at apply time.

The chart also has no Service type/nodePort value (its Service is ClusterIP and
its selector uses `values.labels`), so an exposed instance gets a second,
additive Service rendered here.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra, Vllm
from ..errors import RenderError

#: Chart default image tag: a pinned vLLM nightly, kept explicit so a reinstall
#: does not silently pick up a different vLLM.
IMAGE_REPOSITORY = "vllm/vllm-openai"
IMAGE_TAG = "nightly-af1c01499b289be555c475669ba50a88e96d846e"

#: The labels the chart hardcodes on the pod (see constraint 1).
POD_LABELS = {"environment": "test", "release": "test"}


def render(infra: Infra, instance: Vllm, *, gpu_model: str | None = None) -> dict[str, Any]:
    model = gpu_model or instance.gpu_model
    if not model:
        raise RenderError(
            f"components.vllm[{instance.name}].gpu_model: required when the target "
            "node's nvidia.com/gpu.product label cannot be read (offline render). "
            "The chart's node affinity matches on that value and an empty list "
            "schedules the pod nowhere."
        )

    command = ["vllm", "serve", "/data/model"]
    if instance.served_model_name:
        command += ["--served-model-name", instance.served_model_name]
    if instance.quantization:
        command += ["--quantization", instance.quantization]
    if instance.max_model_len:
        command += ["--max-model-len", str(instance.max_model_len)]
    command += ["--host", "0.0.0.0", "--port", str(instance.service_port)]

    # One GPU per node: a rolling update would start the new pod while the old
    # one still holds the device, and the rollout deadlocks.  Only a multi-replica
    # instance (several GPU nodes) can roll.
    strategy = "Recreate" if instance.replicas <= 1 else "RollingUpdate"

    return {
        "replicaCount": instance.replicas,
        "image": {
            "repository": IMAGE_REPOSITORY,
            "tag": IMAGE_TAG,
            "command": command,
        },
        "containerPort": instance.service_port,
        "servicePort": instance.service_port,
        "deploymentStrategy": {"type": strategy},
        "resources": {
            "requests": {"cpu": 4, "memory": "16Gi", "nvidia.com/gpu": 1},
            "limits": {"cpu": 4, "memory": "16Gi", "nvidia.com/gpu": 1},
        },
        "gpuModels": [model],
        "nodeSelector": {instance.label: "true"},
        "extraInit": {
            "modelDownload": {
                "enabled": True,
                "mode": "huggingface",
                "huggingface": {"modelId": instance.model_id},
            },
            "pvcStorage": instance.storage,
            "storageClassName": infra.cluster.registry.storage_class,
        },
    }


def service(instance: Vllm) -> dict[str, Any] | None:
    """A NodePort in front of the instance, when the config asks for one."""
    if instance.node_port is None:
        return None
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": f"{instance.name}-nodeport",
            "namespace": instance.namespace,
        },
        "spec": {
            "type": "NodePort",
            "selector": dict(POD_LABELS),
            "ports": [
                {
                    "name": "http",
                    "port": instance.service_port,
                    "targetPort": instance.service_port,
                    "nodePort": instance.node_port,
                }
            ],
        },
    }
