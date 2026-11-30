"""Placement, executed against the cluster.

Three operations, and the order between them is what makes placement correct:

1. **labels** -- reconcile ``ka6g.io/<component>=true`` onto exactly the nodes the
   config allows, and remove it from nodes it no longer allows.  Done once, by
   the ``placement`` step.
2. **taint** -- mark every *other* node ``NoSchedule`` for the duration of a
   component's install.  This is not belt-and-braces: the non-RT RIC uses
   ``smo-storage`` (``openebs.io/local``, ``WaitForFirstConsumer``), so its PVs
   bind to whichever node the first pod lands on.  Patching afterwards cannot
   move a bound volume, and the pods would stay Pending forever.
3. **patch** -- merge the nodeSelector into every Deployment/StatefulSet/CronJob
   in the component's namespaces, so the placement survives a restart after the
   taint is gone.

DaemonSets are deliberately not patched (they must reach every node), and
completed Jobs are skipped (their pod template is immutable).
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from .config import Infra
from .sh import Runner

#: Taint applied to the nodes a component may NOT run on.
TAINT_KEY = "ka6g.io/install-target"

#: Kinds that get a placement patch.  No DaemonSets: see the module docstring.
PATCHABLE = {
    "Deployment": "deployment",
    "StatefulSet": "statefulset",
    "CronJob": "cronjob",
}


def apply_labels(sh: Runner, infra: Infra, desired: Mapping[str, Any]) -> None:
    """Converge the component labels on the nodes.

    Removal matters as much as addition: a node taken out of ``nodes:`` keeps a
    stale label otherwise, and the next component that lists it looks placed
    when it is not.
    """
    specs = desired.get("components") or {}
    managed = {spec["label"] for spec in specs.values()}

    wanted: dict[str, dict[str, str]] = {}
    for spec in specs.values():
        for node in spec["nodes"]:
            wanted.setdefault(node, {})[spec["label"]] = spec["value"]
    for node, labels in (desired.get("extraNodeLabels") or {}).items():
        wanted.setdefault(node, {}).update(labels)

    current = _current_labels(sh, infra)
    for node in infra.nodes:
        have = current.get(node, {})
        for key, value in wanted.get(node, {}).items():
            if have.get(key) != value:
                sh.run(
                    ["kubectl", "label", "node", node, f"{key}={value}", "--overwrite"],
                    note=f"{node}: {key}={value}",
                )
        for key in sorted(managed - set(wanted.get(node, {}))):
            if key in have:
                sh.run(
                    ["kubectl", "label", "node", node, f"{key}-"],
                    note=f"{node}: drop stale {key}",
                )


def begin(sh: Runner, infra: Infra, desired: Mapping[str, Any], component: str) -> list[str]:
    """Taint every node the component may not use.  Returns the tainted nodes."""
    spec = (desired.get("components") or {}).get(component)
    allowed = set(spec["nodes"]) if spec else set()
    # Before adding ours, drop whatever a killed run left behind.  `end()` only
    # knows about the taints its own `begin()` created, so a run that never
    # reached its `finally` leaves taints that are indistinguishable, to the
    # scheduler, from a bug in this installer: pods simply never schedule.
    clear_taints(sh, infra)
    if not allowed:
        return []  # unconstrained: the scheduler decides, nothing to funnel
    tainted: list[str] = []
    for node in infra.nodes:
        if node in allowed:
            continue
        sh.run(
            [
                "kubectl",
                "taint",
                "node",
                node,
                f"{TAINT_KEY}=:NoSchedule",
                "--overwrite",
            ],
            note=f"{component}: keep off {node} while it installs",
        )
        tainted.append(node)
    return tainted


def end(sh: Runner, tainted: list[str]) -> None:
    """Remove the taints.  Always called, including after a failed install."""
    for node in tainted:
        sh.run(
            ["kubectl", "taint", "node", node, f"{TAINT_KEY}-"],
            note=f"release {node}",
            check=False,
        )


def clear_taints(sh: Runner, infra: Infra) -> list[str]:
    """Remove ``TAINT_KEY`` from every node that carries it.  Returns them.

    Convergence instead of bookkeeping.  An interrupted install -- Ctrl-C, the
    step timeout, a closed terminal sending SIGHUP, ``pkill`` -- skips the
    ``finally`` that calls :func:`end`, and the taint then survives in the
    cluster.  The next install's own Job then reports

        0/3 nodes are available: 3 node(s) had untolerated taint(s)

    which reads like a broken scheduler rather than like our own leftover.  The
    taint is only ever correct *during* one component's install, so anything
    present when a component starts is stale by definition.
    """
    cleared: list[str] = []
    for node, keys in current_taints(sh, infra).items():
        if TAINT_KEY not in keys:
            continue
        sh.run(
            ["kubectl", "taint", "node", node, f"{TAINT_KEY}-"],
            note=f"{node}: clearing a stale {TAINT_KEY} taint",
        )
        cleared.append(node)
    return cleared


def patch_workloads(sh: Runner, desired: Mapping[str, Any], component: str) -> None:
    """Merge the component's nodeSelector into its workloads (idempotent).

    Two cases are deliberately skipped:

    * ``nodes: []`` -- no label was written, so a nodeSelector would make every
      pod unschedulable;
    * ``nodes`` covering every node -- the taint already placed the pods and
      placement is trivially satisfied, so patching would only force a full
      rollout of every workload for nothing (measured: it restarts the whole RIC
      on a single-node cluster).
    """
    spec = (desired.get("components") or {}).get(component)
    if not spec or not spec["nodes"]:
        return
    every_node = set(desired.get("allNodes") or ())
    if every_node and set(spec["nodes"]) >= every_node:
        print(f"  {component}: every node is allowed, no placement patch needed")
        return
    selector = {spec["label"]: spec["value"]}
    for namespace in spec["namespaces"]:
        raw = sh.capture(
            [
                "kubectl",
                "-n",
                namespace,
                "get",
                "deploy,sts,cronjob",
                "-o",
                "json",
            ],
            check=False,
        )
        if not raw:
            continue  # namespace absent, or dry-run
        for item in _items(raw):
            sh.run(_patch_argv(namespace, item, selector), check=False)


def _patch_argv(namespace: str, item: Mapping[str, Any], selector: Mapping[str, str]) -> list[str]:
    kind = str(item.get("kind"))
    name = str(item["metadata"]["name"])
    if kind == "CronJob":
        current = (
            item.get("spec", {})
            .get("jobTemplate", {})
            .get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("nodeSelector")
            or {}
        )
    else:
        current = item.get("spec", {}).get("template", {}).get("spec", {}).get("nodeSelector") or {}

    merged = {**current, **selector}
    patch: Any = {"spec": {"template": {"spec": {"nodeSelector": merged}}}}
    if kind == "CronJob":
        patch = {"spec": {"jobTemplate": {"spec": {"template": {"spec": {"nodeSelector": merged}}}}}}
    return [
        "kubectl",
        "-n",
        namespace,
        "patch",
        PATCHABLE[kind],
        name,
        "--type=merge",
        "-p",
        json.dumps(patch, separators=(",", ":")),
    ]


def _items(raw: str) -> list[Mapping[str, Any]]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return [
        item
        for item in data.get("items") or []
        if item.get("kind") in PATCHABLE
        # A finished Job's pod template cannot be patched; a CronJob is fine.
        and not (item.get("kind") == "Job" and item.get("status", {}).get("completionTime"))
    ]


def _current_labels(sh: Runner, infra: Infra) -> dict[str, dict[str, str]]:
    raw = sh.capture(["kubectl", "get", "nodes", "-o", "json"], check=False)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return {
        item["metadata"]["name"]: dict(item["metadata"].get("labels") or {})
        for item in data.get("items") or []
        if item.get("metadata", {}).get("name") in infra.nodes
    }


def current_taints(sh: Runner, infra: Infra) -> dict[str, set[str]]:
    """Taint keys per node, for the nodes this cluster manages."""
    raw = sh.capture(["kubectl", "get", "nodes", "-o", "json"], check=False)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return {
        item["metadata"]["name"]: {
            str(taint.get("key"))
            for taint in item.get("spec", {}).get("taints") or []
            if taint.get("key")
        }
        for item in data.get("items") or []
        if item.get("metadata", {}).get("name") in infra.nodes
    }
