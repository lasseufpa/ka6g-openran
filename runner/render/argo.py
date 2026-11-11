"""Argo inputs derived from the testbed description.

The ops WorkflowTemplate runs a fixed *shape* of checks; what varies per site is
how many cores and gNBs exist and where they live.  Two artefacts bridge that:

``argo/instances.json``
    The catalog the fan-out consumes: one entry per core and one per gNB, with
    the namespaces the gate scripts need.  This is plain data, so the template
    can iterate it with ``withItems``/``withParam`` instead of hardcoding
    ``ran``/``core``.

``argo/rbac.generated.yaml``
    Role + RoleBinding for every namespace the plan uses that the hand-written
    ``ops/argo/rbac.yaml`` does not already cover.  The gates run as
    ``ka6g-ops`` inside the cluster, so a namespace without a Role fails with
    ``forbidden`` — which the scripts report as an *undetermined* verdict, not
    as a missing permission.  That silent downgrade is why this has to be
    generated rather than remembered.

The Role bodies are cloned from the reference entries in ``ops/argo/rbac.yaml``
(read-only), so the least-privilege rules stay in exactly one place.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from ..addressing import AddressPlan
from ..errors import RenderError
from .gnb import profile as gnb_profile_for

CORE_AMF = "open5gs-amf"
CORE_UPF = "open5gs-upf"

#: Namespaces the hand-written rbac.yaml already covers, and which reference
#: Role to clone for each role of a namespace.
_REFERENCE_ROLE = {
    "core": "core",
    "ran": "ran",
    "transport": "tp-net",
}


def rbac_path() -> Path:
    return Path(__file__).resolve().parents[2] / "ops" / "argo" / "rbac.yaml"


def template_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "ops"
        / "argo"
        / "workflowtemplate-ops.yaml"
    )


def cronworkflow_path() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "ops"
        / "argo"
        / "cronworkflow-reconcile.yaml"
    )


#: Matches the `stacks` argument entry in the WorkflowTemplate.
_STACKS_VALUE = re.compile(
    r"(?m)^(?P<lead>[ ]*)- name: stacks\n(?P<ind>[ ]*)value:[^\n]*$"
)

#: Matches the `schedules:` key and the first entry under it in the
#: CronWorkflow.  Comments above the key are untouched, which is why the file is
#: patched as text instead of being re-serialised.
_SCHEDULES_BLOCK = re.compile(
    r"(?m)^(?P<key>[ ]*schedules:\n)(?P<indent>[ ]*)- [^\n]*$"
)


def _argument_pattern(name: str) -> re.Pattern[str]:
    """Match one `- name: <name>` / `value:` pair in an arguments block."""
    return re.compile(
        rf"(?m)^(?P<lead>[ ]*)- name: {re.escape(name)}\n(?P<ind>[ ]*)value:[^\n]*$"
    )


#: The optional-radio toggle.  Rendered from `nori.enabled` so the loop cannot
#: check a component the config does not deploy.
_NORI_GATE = _argument_pattern("noriGate")

#: The per-run ceiling, present in BOTH files (the template's spec and the
#: CronWorkflow's workflowSpec).  It is duplicated by design -- the cron copy is
#: the one visible on a real Workflow object -- so both are patched together.
_DEADLINE = re.compile(r"(?m)^(?P<lead>[ ]*)activeDeadlineSeconds:[ \t]*\d+$")


def render_workflow_template(plan: AddressPlan) -> str:
    """The ops WorkflowTemplate with its `stacks` argument filled in.

    The template defines the *shape* of the loop; the list of gNB/core stacks is
    a parameter, so the number of radios is data.  The manifest is rewritten
    textually rather than re-serialised, because the file carries load-bearing
    comments that a YAML round-trip would destroy.

    The rendered document is re-parsed before being returned: a quoting mistake
    here would otherwise only show up when Argo rejects the object.
    """
    path = template_path()
    if not path.exists():  # pragma: no cover - repo layout guard
        raise RenderError(f"{path}: ops WorkflowTemplate not found")
    text = path.read_text(encoding="utf-8")

    stacks = json.dumps(render_instances(plan)["stacks"], separators=(",", ":"))

    def _replace(match: re.Match[str]) -> str:
        return f"{match.group('lead')}- name: stacks\n{match.group('ind')}value: '{stacks}'"

    rendered, count = _STACKS_VALUE.subn(_replace, text)
    if count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: stacks` argument to fill in, "
            f"found {count}. The template layout changed - update "
            f"runner/render/argo.py rather than deploying a loop that watches "
            f"the wrong stacks."
        )

    nori_gate = "true" if plan.testbed.nori.enabled else "false"

    def _replace_gate(match: re.Match[str]) -> str:
        return f"{match.group('lead')}- name: noriGate\n{match.group('ind')}value: \"{nori_gate}\""

    rendered, gate_count = _NORI_GATE.subn(_replace_gate, rendered)
    if gate_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: noriGate` argument to fill "
            f"in, found {gate_count}. Without it the loop would keep the "
            f"hand-written default and never check the simulated radio."
        )

    try:
        parsed = yaml.safe_load(rendered)
    except yaml.YAMLError as exc:  # pragma: no cover - defensive
        raise RenderError(f"{path}: rendered template is not valid YAML: {exc}") from exc
    parameters = {
        p["name"]: p.get("value")
        for p in parsed["spec"]["arguments"]["parameters"]
    }
    if json.loads(parameters["stacks"]) != render_instances(plan)["stacks"]:
        raise RenderError(f"{path}: the rendered `stacks` value did not round-trip")
    if parameters["noriGate"] != nori_gate:
        raise RenderError(
            f"{path}: rendered noriGate is {parameters['noriGate']!r}, "
            f"expected {nori_gate!r}"
        )
    return _apply_deadline(rendered, path, plan)


def _apply_deadline(text: str, path: Path, plan: AddressPlan) -> str:
    """Write ``argo.deadline_seconds`` into every ``activeDeadlineSeconds``.

    One run has to fit inside one tick: the CronWorkflow uses
    ``concurrencyPolicy: Forbid``, so a run that outlives its tick does not run
    late, it makes the NEXT tick be skipped.  Both numbers therefore come from
    the config and ``runner.config`` warns when they stop being compatible.
    """
    deadline = plan.testbed.argo_deadline_seconds

    def _replace(match: re.Match[str]) -> str:
        return f"{match.group('lead')}activeDeadlineSeconds: {deadline}"

    rendered, count = _DEADLINE.subn(_replace, text)
    if count != 1:
        raise RenderError(
            f"{path}: expected exactly one activeDeadlineSeconds to fill in, "
            f"found {count}. Without it the run keeps the manifest's literal "
            f"instead of argo.deadline_seconds."
        )
    try:
        parsed = yaml.safe_load(rendered)
    except yaml.YAMLError as exc:  # pragma: no cover - defensive
        raise RenderError(f"{path}: rendered manifest is not valid YAML: {exc}") from exc
    spec = parsed.get("spec") or {}
    seen = spec.get("activeDeadlineSeconds")
    if seen is None:
        seen = (spec.get("workflowSpec") or {}).get("activeDeadlineSeconds")
    if seen != deadline:
        raise RenderError(
            f"{path}: rendered activeDeadlineSeconds is {seen!r}, expected {deadline}"
        )
    return rendered


def render_cronworkflow(plan: AddressPlan) -> str:
    """The reconcile CronWorkflow with ``argo.schedule`` as its tick.

    Everything else -- ``dryRun: "false"``, ``concurrencyPolicy: Forbid``, the
    retained-history limits, the ``workflowTemplateRef`` -- stays exactly as the
    hand-written manifest has it.  Only the cadence is site data, so only the
    cadence is generated: an operator who reads the CronWorkflow in the cluster
    still sees the comments explaining why each other value is what it is.

    Re-parsed before being returned, because ``kubectl apply`` accepts a
    malformed schedule and the CronWorkflow then simply never fires.
    """
    path = cronworkflow_path()
    if not path.exists():  # pragma: no cover - repo layout guard
        raise RenderError(f"{path}: reconcile CronWorkflow not found")
    schedule = plan.testbed.argo_schedule
    text = path.read_text(encoding="utf-8")

    def _replace(match: re.Match[str]) -> str:
        return f"{match.group('key')}{match.group('indent')}- \"{schedule}\""

    rendered, count = _SCHEDULES_BLOCK.subn(_replace, text)
    if count != 1:
        raise RenderError(
            f"{path}: expected exactly one `schedules:` entry to fill in, found "
            f"{count}. The manifest layout changed - update "
            f"runner/render/argo.py rather than deploying a loop that keeps the "
            f"hardcoded cadence."
        )

    try:
        parsed = yaml.safe_load(rendered)
    except yaml.YAMLError as exc:  # pragma: no cover - defensive
        raise RenderError(f"{path}: rendered CronWorkflow is not valid YAML: {exc}") from exc
    if parsed["spec"]["schedules"] != [schedule]:
        raise RenderError(
            f"{path}: rendered `schedules` is {parsed['spec']['schedules']!r}, "
            f"expected [{schedule!r}]"
        )
    return _apply_deadline(rendered, path, plan)


def render_instances(plan: AddressPlan) -> dict[str, Any]:
    """The catalog of cores and gNBs the ops loop must check."""
    testbed = plan.testbed
    cores = [
        {
            "id": core.id,
            "namespace": core.namespace,
            "node": core.control_node,
            "upfNode": core.upf_node,
            "amfDeploy": CORE_AMF,
            "upfDeploy": CORE_UPF,
            "gnbs": [g.id for g in testbed.gnbs if g.core == core.id],
        }
        for core in testbed.cores
    ]
    gnbs = [
        {
            "id": gnb.id,
            "namespace": gnb.namespace,
            "node": gnb.node,
            "core": gnb.core,
            "coreNamespace": testbed.core(gnb.core).namespace,
            # The gate script targets this Deployment, so it has to follow the
            # implementation the config selects -- an "ocudu-gnb" here would
            # point every check at the wrong object once another kind is used.
            "gnbDeploy": gnb_profile_for(gnb.kind).deploy,
        }
        for gnb in testbed.gnbs
    ]
    return {
        "transport": (
            {"namespace": testbed.transport.namespace}
            if testbed.transport.enabled
            else None
        ),
        "cores": cores,
        "gnbs": gnbs,
        # What a `withItems` fan-out iterates: one entry per gNB, carrying both
        # namespaces the gate scripts need.  Two gNBs on the same core therefore
        # produce two entries that share `nsCore`.
        "stacks": [
            {
                "id": gnb.id,
                "nsCore": testbed.core(gnb.core).namespace,
                "nsRan": gnb.namespace,
                "gnbDeploy": gnb_profile_for(gnb.kind).deploy,
                "amfDeploy": CORE_AMF,
            }
            for gnb in testbed.gnbs
        ],
    }


def render_rbac(plan: AddressPlan) -> list[dict[str, Any]]:
    """Extra Role/RoleBinding objects for the non-reference namespaces."""
    path = rbac_path()
    if not path.exists():  # pragma: no cover - repo layout guard
        return []
    documents = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]

    roles: dict[str, dict[str, Any]] = {}
    bindings: dict[str, dict[str, Any]] = {}
    for document in documents:
        namespace = (document.get("metadata") or {}).get("namespace")
        if document.get("kind") == "Role":
            roles[namespace] = document
        elif document.get("kind") == "RoleBinding":
            bindings[namespace] = document

    wanted: list[tuple[str, str]] = []  # (namespace, reference role namespace)
    if plan.testbed.transport.enabled:
        wanted.append((plan.testbed.transport.namespace, "transport"))
    for core in plan.testbed.cores:
        wanted.append((core.namespace, "core"))
    for gnb in plan.testbed.gnbs:
        wanted.append((gnb.namespace, "ran"))

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for namespace, role_kind in wanted:
        if namespace in seen or namespace in roles:
            continue
        seen.add(namespace)
        reference_ns = _REFERENCE_ROLE[role_kind]
        role_template = roles.get(reference_ns)
        binding_template = bindings.get(reference_ns)
        if role_template is None or binding_template is None:
            raise ValueError(
                f"{path}: no reference Role/RoleBinding in namespace "
                f"{reference_ns!r} to clone for {namespace!r}"
            )
        out.append(_renamespace(role_template, namespace))
        out.append(_renamespace(binding_template, namespace))
    return out


def _renamespace(document: dict[str, Any], namespace: str) -> dict[str, Any]:
    import copy

    clone = copy.deepcopy(document)
    clone.setdefault("metadata", {})["namespace"] = namespace
    return clone
