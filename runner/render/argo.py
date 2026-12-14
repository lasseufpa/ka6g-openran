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
from ..config import RadioFrontend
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
    """Match one ``- name: <name>`` / ``value:`` pair of the TOP-LEVEL arguments.

    The six-space lead is load-bearing, not cosmetic: ``sims`` is also passed to
    individual steps, and a step argument written in block form would otherwise
    match here too -- the replacement would then hit two places and the
    round-trip check would fail with a count of 2.  Step arguments in this
    template use the inline flow form (``- {name: sims, value: ...}``), but
    relying on that is a trap for whoever reformats the file, so the pattern
    pins the indentation of ``spec.arguments.parameters`` instead.
    """
    return re.compile(
        rf"(?m)^(?P<lead> {{6}})- name: {re.escape(name)}\n(?P<ind> *)value:[^\n]*$"
    )


#: The optional-radio toggle.  Rendered from `nori.enabled` so the loop cannot
#: check a component the config does not deploy.
_NORI_GATE = _argument_pattern("noriGate")

#: The SIMULATED RAN.  `simGate` is on exactly when the scenario deploys a
#: `kind: ueransim` gNB, and `sims` is the fleet the gate must judge -- one entry
#: per UERANSIM release, because that is how the chart deploys them.
_SIM_GATE = _argument_pattern("simGate")
_SIMS = _argument_pattern("sims")
#: The CCC xApp.  On only when the scenario lists it in `xapps`.  Every step of
#: `chain-ccc` is already guarded by this parameter, so writing "false" is all
#: it takes to keep the loop from checking (and, as an acting loop, restarting)
#: an xApp the config never deploys.
_CCC_GATE = _argument_pattern("cccGate")
#: The rApp.  On only when the scenario lists one in `rapps`: the rAppManager
#: and its chart are outside this repository, so a scenario without one must not
#: carry a permanent red row (and an acting loop must not restart a Deployment
#: the ACM never created).
_RAPP_GATE = _argument_pattern("rappGate")
#: The OCUDU gNB gate.  ON whenever the scenario deploys a real gNB.  Its width
#: is data: `gnbFunctions` names one function for a monolithic gNB and three for
#: a CU/DU split, so the loop runs one gate per function (see
#: `verify-gnb-function.sh`).  "Real" excludes a simulated gNB, whose health is
#: observed through the core's counters instead.
_GNB_GATE = _argument_pattern("gnbGate")

#: The functions each gNB gate must judge, as `["<deploy>:<role>", ...]`.  One
#: list for the whole scenario, so the final assertion in `assert-healthy` sees
#: the same rows the per-stack chain ran.
_GNB_ASSERTIONS = _argument_pattern("gnbAssertions")
#: The host PTP synchroniser gate.  ON exactly when the scenario declares PTP
#: interfaces on a radio node (which is what an O-RU using OCUDU or OAI needs).
#: `ptpTargets` names the expected DaemonSets, so a missing per-node release is
#: reported as gate:ptp instead of being silently left out of discovery.
_PTP_GATE = _argument_pattern("ptpGate")
_PTP_TARGETS = _argument_pattern("ptpTargets")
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

    sims = render_instances(plan)["sims"]
    sim_gate = "true" if sims else "false"

    def _replace_sim_gate(match: re.Match[str]) -> str:
        return f"{match.group('lead')}- name: simGate\n{match.group('ind')}value: \"{sim_gate}\""

    rendered, sim_gate_count = _SIM_GATE.subn(_replace_sim_gate, rendered)
    if sim_gate_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: simGate` argument to fill "
            f"in, found {sim_gate_count}. Without it the loop would keep the "
            f"hand-written default and never check the UERANSIM fleet."
        )

    def _replace_sims(match: re.Match[str]) -> str:
        payload = json.dumps(sims, separators=(",", ":"))
        return f"{match.group('lead')}- name: sims\n{match.group('ind')}value: '{payload}'"

    rendered, sims_count = _SIMS.subn(_replace_sims, rendered)
    if sims_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: sims` argument to fill in, "
            f"found {sims_count}. The gate reads the fleet from it."
        )

    ccc_gate = "true" if "ccc" in plan.testbed.xapps else "false"

    def _replace_ccc_gate(match: re.Match[str]) -> str:
        return f"{match.group('lead')}- name: cccGate\n{match.group('ind')}value: \"{ccc_gate}\""

    rendered, ccc_gate_count = _CCC_GATE.subn(_replace_ccc_gate, rendered)
    if ccc_gate_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: cccGate` argument to fill "
            f"in, found {ccc_gate_count}. Without it a scenario that does not "
            f"deploy CCC would still be gated on it."
        )

    rapp_gate = "true" if plan.testbed.rapps else "false"

    def _replace_rapp_gate(match: re.Match[str]) -> str:
        return f"{match.group('lead')}- name: rappGate\n{match.group('ind')}value: \"{rapp_gate}\""

    rendered, rapp_gate_count = _RAPP_GATE.subn(_replace_rapp_gate, rendered)
    if rapp_gate_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: rappGate` argument to fill "
            f"in, found {rapp_gate_count}. Without it a scenario that deploys an "
            f"rApp would never have it checked, and one that does not would be "
            f"gated on a Deployment the ACM never created."
        )

    gnb_gate = "true" if render_instances(plan)["gnbGate"] else "false"

    def _replace_gnb_gate(match: re.Match[str]) -> str:
        return f"{match.group('lead')}- name: gnbGate\n{match.group('ind')}value: \"{gnb_gate}\""

    rendered, gnb_gate_count = _GNB_GATE.subn(_replace_gnb_gate, rendered)
    if gnb_gate_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: gnbGate` argument to fill "
            f"in, found {gnb_gate_count}. Leaving the manifest's literal would "
            f"gate a scenario that deploys no real gNB, or skip one that does."
        )

    gnb_assertions = json.dumps(
        render_instances(plan)["gnbAssertions"], separators=(",", ":")
    )

    def _replace_gnb_assertions(match: re.Match[str]) -> str:
        return (
            f"{match.group('lead')}- name: gnbAssertions\n"
            f"{match.group('ind')}value: '{gnb_assertions}'"
        )

    rendered, gnb_assertions_count = _GNB_ASSERTIONS.subn(
        _replace_gnb_assertions, rendered
    )
    if gnb_assertions_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: gnbAssertions` argument to "
            f"fill in, found {gnb_assertions_count}. The final assertion reads "
            f"the gNB rows from it."
        )

    ptp_targets = render_instances(plan)["ptpTargets"]
    ptp_gate = "true" if ptp_targets else "false"

    def _replace_ptp_gate(match: re.Match[str]) -> str:
        return f"{match.group('lead')}- name: ptpGate\n{match.group('ind')}value: \"{ptp_gate}\""

    rendered, ptp_gate_count = _PTP_GATE.subn(_replace_ptp_gate, rendered)
    if ptp_gate_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: ptpGate` argument to fill "
            f"in, found {ptp_gate_count}. An O-RU scenario without this gate "
            f"could report gate:ru while the real fault is local PTP."
        )

    ptp_targets_json = json.dumps(ptp_targets, separators=(",", ":"))

    def _replace_ptp_targets(match: re.Match[str]) -> str:
        return (
            f"{match.group('lead')}- name: ptpTargets\n"
            f"{match.group('ind')}value: '{ptp_targets_json}'"
        )

    rendered, ptp_targets_count = _PTP_TARGETS.subn(_replace_ptp_targets, rendered)
    if ptp_targets_count != 1:
        raise RenderError(
            f"{path}: expected exactly one `- name: ptpTargets` argument to "
            f"fill in, found {ptp_targets_count}. The PTP gate reads the "
            f"expected synchroniser DaemonSets from it."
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
    if parameters["simGate"] != sim_gate:
        raise RenderError(
            f"{path}: rendered simGate is {parameters['simGate']!r}, "
            f"expected {sim_gate!r}"
        )
    if json.loads(parameters["sims"]) != sims:
        raise RenderError(f"{path}: the rendered `sims` value did not round-trip")
    if parameters["cccGate"] != ccc_gate:
        raise RenderError(
            f"{path}: rendered cccGate is {parameters['cccGate']!r}, "
            f"expected {ccc_gate!r}"
        )
    if parameters["rappGate"] != rapp_gate:
        raise RenderError(
            f"{path}: rendered rappGate is {parameters['rappGate']!r}, "
            f"expected {rapp_gate!r}"
        )
    if parameters["gnbGate"] != gnb_gate:
        raise RenderError(
            f"{path}: rendered gnbGate is {parameters['gnbGate']!r}, "
            f"expected {gnb_gate!r}"
        )
    if json.loads(parameters["gnbAssertions"]) != render_instances(plan)["gnbAssertions"]:
        raise RenderError(
            f"{path}: the rendered `gnbAssertions` value did not round-trip"
        )
    if parameters["ptpGate"] != ptp_gate:
        raise RenderError(
            f"{path}: rendered ptpGate is {parameters['ptpGate']!r}, "
            f"expected {ptp_gate!r}"
        )
    if json.loads(parameters["ptpTargets"]) != ptp_targets:
        raise RenderError(
            f"{path}: the rendered `ptpTargets` value did not round-trip"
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


def _gnb_functions(gnb: Any, pair_by_id: dict[str, Any]) -> list[str]:
    """``<deploy>:<role>`` for each gate the loop must run for this gNB.

    The count is data, not a mode: a monolithic gNB is ONE function and a CU/DU
    split is three, and both are judged by ``verify-gnb-function.sh`` — which
    reads the deployment and the role from ``GNB_FUNCTION`` and therefore knows
    which planes belong to the thing it is looking at.

    Roles come from ``render.split`` so that the function naming (and the
    container and log path each role implies) exists in exactly one place.
    """
    if not gnb.is_split:
        return [f"{gnb_profile_for(gnb.kind).deploy}:monolithic"]

    from .split import components as split_components

    pair = pair_by_id.get(gnb.id)
    if pair is None:  # pragma: no cover - the plan always carries its pairs
        raise RenderError(f"{gnb.id}: no addressing pair, cannot name its functions")
    return [f"{entry.name}:{entry.role}" for entry in split_components(pair)]


def render_instances(plan: AddressPlan) -> dict[str, Any]:
    """The catalog of cores and gNBs the ops loop must check."""
    from .ptp import targets as ptp_render_targets
    from .ueransim import releases as ueransim_releases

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
            "kind": gnb.kind.value,
            # The gate script targets this Deployment, so it has to follow the
            # implementation the config selects -- an "ocudu-gnb" here would
            # point every check at the wrong object once another kind is used.
            # A simulated gNB and a split gNB have no gate yet (see `stacks`),
            # so they name none.
            "gnbDeploy": (
                None
                if gnb.simulated or gnb.is_split
                else gnb_profile_for(gnb.kind).deploy
            ),
            #: ``monolithic`` runs as one Deployment; ``cu-du`` as three.
            "split": gnb.split.value,
        }
        for gnb in testbed.gnbs
    ]
    #: Real radios: everything the ops loop is expected to judge itself.
    real_gnbs = [gnb for gnb in testbed.gnbs if not gnb.simulated]
    #: The addressing plan of each gNB, needed to name the split functions.
    pair_by_id = {pair.pair.gnb.id: pair for pair in plan.pairs}
    ptp_targets_list = [
        {
            "node": target.node,
            "release": target.name,
            "role": target.settings.role.value,
        }
        for target in ptp_render_targets(plan)
    ]
    # Every real O-RU radio needs a locked host clock. An O-RU scenario that
    # forgot the PTP NIC block is still an O-RU scenario: the gate must run and
    # fail loudly (no declared target / no linuxptp DaemonSet) instead of
    # silently skipping the clock check.
    has_oran_radio = any(
        not gnb.simulated and gnb.radio.frontend is RadioFrontend.ORAN
        for gnb in testbed.gnbs
    )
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
        #
        # Simulated gNBs are excluded on purpose: `verify-gnb.sh` reads the
        # OCUDU log file and the NGAP SCTP association of a Deployment, and a
        # UERANSIM StatefulSet satisfies neither -- including it would make the
        # loop report a permanent failure for a healthy fleet.  Their health is
        # observed through the core's own counters (gNB-UEs, PDU sessions).
        #
        # A SPLIT gNB joins `stacks` like any other radio: since the gate is
        # per FUNCTION (see `gnbFunctions`), three Deployments with three logs
        # are exactly what it expects, and `gnbDeploy: None` says there is no
        # single Deployment to name.  A simulated gNB still stays out -- its
        # health is observed through the core's own counters.
        "stacks": [
            {
                "id": gnb.id,
                "nsCore": testbed.core(gnb.core).namespace,
                "nsRan": gnb.namespace,
                "gnbDeploy": (
                    None if gnb.is_split else gnb_profile_for(gnb.kind).deploy
                ),
                "amfDeploy": CORE_AMF,
                # One `<deploy>:<role>` per gate the loop must run for this
                # radio: a single entry for a monolithic gNB, three for a split.
                "gnbFunctions": _gnb_functions(gnb, pair_by_id),
            }
            for gnb in real_gnbs
        ],
        # What the `gnbGate` parameter must be, and what `assert-healthy`
        # re-checks: the same rule and the same list, derived once.
        "gnbGate": bool(real_gnbs),
        "gnbAssertions": [
            function for gnb in real_gnbs for function in _gnb_functions(gnb, pair_by_id)
        ],
        # The host PTP synchronisers this scenario must keep locked. One per
        # node with a PTP NIC, and ON for every O-RU radio even when the PTP
        # block is missing, so the clock check cannot silently disappear.
        "ptpGate": bool(ptp_targets_list) or has_oran_radio,
        "ptpTargets": ptp_targets_list,
        # The simulated RAN, in the shape `verify-ueransim.sh` reads: one entry
        # per UERANSIM release (the unit the chart deploys), each naming its
        # gNBs and how many UEs each of them must serve.  `ues` is per gNB, so
        # two groups with different fleet sizes in one release stay accurate.
        "sims": [
            {
                "ns": release.namespace,
                "release": release.name,
                "gnbs": [
                    {"id": pair.pair.gnb.id, "ues": pair.ue_count}
                    for pair in release.pairs
                ],
            }
            for release in ueransim_releases(plan)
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
