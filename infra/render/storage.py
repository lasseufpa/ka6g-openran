"""Storage prerequisites for the RICs.

`ric-dep` ships the e2term and alarmmanager data volumes as static hostPath
PersistentVolumes with `storageClassName: local-storage`, and its installer
expects a node labelled `local-storage=enable`.  Neither exists on a fresh
kubespray cluster (which only provides the `local-path` dynamic provisioner), so
the class is declared here: a static PV/PVC pair matches on the class *name*, and
without the class object the PVCs sit Pending forever with no event that points
at the cause.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra

STORAGE_CLASS = "local-storage"


def render(infra: Infra) -> dict[str, Any]:
    return {
        "apiVersion": "storage.k8s.io/v1",
        "kind": "StorageClass",
        "metadata": {
            "name": STORAGE_CLASS,
            "labels": {"app.kubernetes.io/managed-by": "ka6g-infra"},
        },
        "provisioner": "kubernetes.io/no-provisioner",
        "volumeBindingMode": "WaitForFirstConsumer",
        "reclaimPolicy": "Retain",
    }
