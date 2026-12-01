"""Renderers: config + address plan -> the files the charts and tools consume.

Every renderer returns plain Python data (dicts/lists), never files, so the
whole output can be asserted in tests and printed by ``plan`` without touching
the disk.  ``runner.render.write()`` is the only place that writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from ..addressing import AddressPlan
from ..preflight import E2TERM_PORT
from .topology import render_topology

__all__ = ["render_all", "render_topology", "write"]


def render_all(
    plan: AddressPlan,
    *,
    e2term_addr: str | None = None,
    e2term_port: str = E2TERM_PORT,
    influx: Any = None,
) -> dict[str, Any]:
    """Render every component.

    Returns a mapping ``{"<relative path>": <content>}``.  ``content`` is a
    dict for YAML/JSON artifacts.  ``e2term_addr`` is resolved at runtime from
    the RIC Service (it lives in the service CIDR, so it cannot be a constant),
    and ``influx`` from the cluster (see :mod:`runner.observability`).

    Artifacts are keyed by component, not by namespace, so the same tree layout
    works whether one pair or ten are deployed.  The exception is a simulated
    fleet: a Helm release name is only namespace-scoped, so two fleets for one
    core are both `ueransim-<core>` and their values must be kept apart by
    namespace (see `ueransim.Release.values_path`).
    """
    from . import (
        argo,
        core,
        gnb,
        mininet,
        nic,
        nori,
        ptp,
        rapps,
        split,
        ueransim,
        xapps,
    )

    testbed = plan.testbed
    out: dict[str, Any] = {}

    if plan.uses_transport:
        out["mininet/topology.json"] = render_topology(plan)
        out["mininet/values.yaml"] = mininet.render(plan)

    for core_plan in plan.cores:
        if core_plan.gnb_count == 0:
            continue  # unused core: nothing to render (config validation warns)
        out[f"core/{core_plan.core.id}/values.yaml"] = core.render(plan, core_plan)
    for pair in plan.pairs:
        if pair.pair.gnb.simulated:
            # A simulator is one entry of a UERANSIM release, rendered below: it
            # has no OCUDU values and no NADs of its own (the chart creates them).
            continue
        if pair.pair.gnb.is_split:
            # Three Deployments instead of one, so the artifact tree is per
            # FUNCTION (`cu-cp-values.yaml`, ...) and not a single values.yaml.
            out.update(
                split.artifacts(
                    plan,
                    pair,
                    e2term_addr=e2term_addr,
                    e2term_port=e2term_port,
                )
            )
            continue
        out[f"gnb/{pair.pair.gnb.id}/values.yaml"] = gnb.render(
            plan, pair, e2term_addr=e2term_addr, e2term_port=e2term_port
        )
        out[f"gnb/{pair.pair.gnb.id}/nads.yaml"] = gnb.render_nads(plan, pair)

    # One release per (namespace, core) holding that core's simulated fleet.
    for release in ueransim.releases(plan):
        out[release.values_path] = ueransim.render(plan, release)

    # Host NIC preparation, for the nodes that ask for it.  Rendered next to the
    # gNB because it is its precondition: the VF MAC and VLAN must be in place
    # before the gNB binds the VF to DPDK.  One manifest per (node, PF): two
    # radios on one machine may sit on two different NICs.
    for target in nic.targets(plan):
        out[target.artifact] = nic.render(plan, target)

    # PTP synchronisation, also a precondition of the radio: the PHC must be
    # locked before the gNB starts, or the first cell comes up on a free-running
    # clock.  One values file per node, applied by a `ptp-<node>` step.
    for ptp_target in ptp.targets(plan):
        out[ptp_target.artifact] = ptp.values(ptp_target)

    if testbed.xapps:
        out["xapps/descriptors.json"] = xapps.render(plan, influx=influx)

    if testbed.rapps:
        # One manifest, not one file per patched source file: the rApp is a CSAR
        # that must be built from a patched COPY of its repository, so the step
        # gets the whole patch set (and the paths it belongs at) in one place.
        out["rapps/manifest.json"] = rapps.render(plan)

    if testbed.nori.enabled:
        # Plain manifest, not a chart: NORI ships as a Deployment and the E2
        # target has to be the resolved RIC Service address, not the literal
        # baked into the hand-maintained copy.
        out["nori/deployment.yaml"] = nori.render(
            plan, e2term_addr=e2term_addr, e2term_port=e2term_port
        )

    if testbed.argo_enabled:
        out["argo/instances.json"] = argo.render_instances(plan)
        out["argo/rbac.generated.yaml"] = argo.render_rbac(plan)
        out["argo/workflowtemplate-ops.yaml"] = argo.render_workflow_template(plan)
        # Only worth rendering when the loop is actually wanted: the file is
        # what the argo step applies, and a generated CronWorkflow lying around
        # for a `cron: false` config is an invitation to apply it by hand.
        if testbed.argo_cron:
            out["argo/cronworkflow-reconcile.yaml"] = argo.render_cronworkflow(plan)
    return out


def write(rendered: dict[str, Any], outdir: str | Path) -> list[Path]:
    """Write the rendered artifacts under ``outdir``.  Returns the paths."""
    outdir = Path(outdir)
    written: list[Path] = []
    for relpath, content in rendered.items():
        target = outdir / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.suffix == ".json":
            target.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
        elif isinstance(content, str):
            # Already-rendered text (e.g. the ops WorkflowTemplate, whose
            # comments must survive a round-trip through this tool).
            target.write_text(content, encoding="utf-8")
        elif isinstance(content, list):
            # Multi-document YAML (e.g. the two NADs of one gNB).
            body = "".join(
                "---\n" + yaml.safe_dump(doc, sort_keys=False) for doc in content
            )
            target.write_text(body, encoding="utf-8")
        else:
            target.write_text(
                yaml.safe_dump(content, sort_keys=False, default_flow_style=False),
                encoding="utf-8",
            )
        written.append(target)
    return written
