"""NORI: the optional ns-3 radio, from config to manifest to gate.

The hand-maintained `ran-helm-charts/nori/deployment.yaml` hardcodes the E2
terminator (a ClusterIP that changes on every RIC re-install), the node, the
registry and the namespace. These tests pin the properties that make the
generated copy safe on a dynamic testbed: the E2 target comes from the resolved
Service, placement comes from the config, and nothing falls back to a literal.
"""

from __future__ import annotations

import yaml

from runner import addressing, config
from runner.preflight import E2TERM_PORT
from runner.render import argo as argo_render
from runner.render import render_all
from runner.render.nori import ANNOTATION_E2, NORI_DEPLOY, render
from runner.steps import build_deploy, build_destroy
from tests.conftest import reference_config

E2TERM = "10.233.21.173"


def _plan(**nori):
    raw = reference_config()
    raw["nori"] = {"enabled": True, "node": "ka6g-dev-wk00", **nori}
    return addressing.build(config.parse(raw))


def _plan_without_xapps(**nori):
    """For the step tests: the xApp step reads rendered descriptors from disk."""
    raw = reference_config()
    raw["xapps"] = []
    raw["nori"] = {"enabled": True, "node": "ka6g-dev-wk00", **nori}
    return addressing.build(config.parse(raw))


def _args(document) -> str:
    return document["spec"]["template"]["spec"]["containers"][0]["args"][1]


# --------------------------------------------------------------------------- #
# the manifest
# --------------------------------------------------------------------------- #


def test_e2_target_is_the_resolved_service_not_a_literal() -> None:
    manifest = render(_plan(), e2term_addr=E2TERM)
    args = _args(manifest)

    assert f"--ipE2TermRic={E2TERM}" in args
    assert "--ipE2TermRicPort=36421" in args
    assert "--enableE2=True" in args
    # The value baked into the binary/source must not leak into the manifest.
    assert "10.233.21.173" in args and args.count("10.233.21.173") == 1
    annotation = manifest["spec"]["template"]["metadata"]["annotations"]
    # Address AND port: a RIC reinstall can move either, and the annotation is
    # what makes a stale object visible.
    assert annotation[ANNOTATION_E2] == f"{E2TERM}:{E2TERM_PORT}"


def test_e2_port_follows_the_ric_service() -> None:
    """A RIC reinstalled from another ric-dep release serves 36422, not 36421."""
    manifest = render(_plan(), e2term_addr=E2TERM, e2term_port="36422")
    args = _args(manifest)

    assert "--ipE2TermRicPort=36422" in args
    assert "--ipE2TermRicPort=36421" not in args
    annotation = manifest["spec"]["template"]["metadata"]["annotations"]
    assert annotation[ANNOTATION_E2] == f"{E2TERM}:36422"


def test_unresolved_e2_disables_the_interface_and_says_so() -> None:
    """`render` offline must not quietly deploy a simulator that cannot attach."""
    manifest = render(_plan(), e2term_addr=None)
    args = _args(manifest)

    assert "--enableE2=False" in args
    assert "--ipE2TermRic=" not in args
    annotation = manifest["spec"]["template"]["metadata"]["annotations"]
    assert annotation[ANNOTATION_E2] == "unresolved"


def test_placement_namespace_and_registry_come_from_the_config() -> None:
    raw = reference_config()
    raw["nori"] = {
        "enabled": True,
        "namespace": "ran-2",
        "node": "ka6g-dev-wk05",
    }
    plan = addressing.build(config.parse(raw))
    manifest = render(plan, e2term_addr=E2TERM)

    assert manifest["metadata"]["namespace"] == "ran-2"
    pod = manifest["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"kubernetes.io/hostname": "ka6g-dev-wk05"}
    image = pod["containers"][0]["image"]
    assert image == f"{plan.testbed.cluster.registry}/nori:latest"


def test_the_scenario_comes_from_the_config() -> None:
    """Swapping the scenario is a config edit, not a code edit."""
    plan = _plan(
        command=["/bin/bash"],
        args=[
            "-c",
            "cd /home/developer/ns-3-dev && ./ns3 run nori-rc-slicing-demo -- "
            "--simTime=90",
        ],
    )
    args = _args(render(plan, e2term_addr=E2TERM))

    assert "nori-rc-slicing-demo" in args
    assert "--simTime=90" in args
    # The E2 flags are still the runner's, and still last.
    assert args.rstrip().endswith(f"--ipE2TermRicPort=36421")


def test_the_default_invocation_matches_the_original_manifest() -> None:
    raw = reference_config()
    raw["nori"] = {"enabled": True, "node": "ka6g-dev-wk00"}
    plan = addressing.build(config.parse(raw))
    container = render(plan, e2term_addr=E2TERM)["spec"]["template"]["spec"][
        "containers"
    ][0]

    assert container["command"] == ["/bin/bash"]
    assert container["args"][0] == "-c"
    assert container["args"][1] == (
        "cd /home/developer/ns-3-dev && ./ns3 run nori-testbed-scenario -- "
        "--simTime=0 --enableE2=True --ipE2TermRic=10.233.21.173 "
        "--ipE2TermRicPort=36421"
    )


def test_a_plain_argv_gets_the_flags_as_separate_elements() -> None:
    """No `-c`, so there is no script text to append to."""
    plan = _plan(
        command=["/opt/nori"],
        args=["run", "nori-testbed-scenario", "--", "--simTime=0"],
    )
    manifest = render(plan, e2term_addr=E2TERM)
    container = manifest["spec"]["template"]["spec"]["containers"][0]

    assert container["command"] == ["/opt/nori"]
    assert container["args"][-3:] == [
        "--enableE2=True",
        f"--ipE2TermRic={E2TERM}",
        "--ipE2TermRicPort=36421",
    ]


def test_manifest_survives_a_yaml_round_trip() -> None:
    """The file is written with safe_dump, so it must be plain data."""
    document = yaml.safe_load(yaml.safe_dump(render(_plan(), e2term_addr=E2TERM)))
    assert document["kind"] == "Deployment"
    assert document["spec"]["selector"]["matchLabels"]["app"] == NORI_DEPLOY


# --------------------------------------------------------------------------- #
# rendering, steps and the loop
# --------------------------------------------------------------------------- #


def test_render_all_includes_nori_only_when_enabled() -> None:
    off = render_all(_plan(enabled=False), e2term_addr=E2TERM)
    assert "nori/deployment.yaml" not in off

    on = render_all(_plan(enabled=True), e2term_addr=E2TERM)
    assert on["nori/deployment.yaml"]["kind"] == "Deployment"


def test_deploy_and_destroy_carry_the_nori_step() -> None:
    from pathlib import Path

    plan = _plan_without_xapps()
    names = [s.name for s in build_deploy(plan, Path("/tmp"), e2term_addr=E2TERM).steps]
    assert names.index("nori") > names.index("gnb-gnb1")

    destroyed = [s.name for s in build_destroy(plan).steps]
    assert "nori" in destroyed
    # Teardown is reverse order: NORI leaves before the gNB release.
    assert destroyed.index("nori") < destroyed.index("gnb-gnb1")


def test_no_nori_step_when_disabled() -> None:
    from pathlib import Path

    plan = _plan_without_xapps(enabled=False)
    assert "nori" not in [s.name for s in build_deploy(plan, Path("/tmp")).steps]
    assert "nori" not in [s.name for s in build_destroy(plan).steps]


def test_workflow_template_renders_the_gate_from_the_config() -> None:
    for enabled, expected in ((True, "true"), (False, "false")):
        document = yaml.safe_load(
            argo_render.render_workflow_template(_plan(enabled=enabled))
        )
        arguments = {
            p["name"]: p["value"]
            for p in document["spec"]["arguments"]["parameters"]
        }
        assert arguments["noriGate"] == expected

        templates = {t["name"]: t for t in document["spec"]["templates"]}
        # The gate is on the calling step, so the chain stays usable on its own.
        step = next(
            s
            for call in templates["reconcile-all"]["steps"]
            for s in call
            if s["name"] == "nori"
        )
        assert step["when"] == "{{workflow.parameters.noriGate}} == true"
