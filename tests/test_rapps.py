"""The rApp: config selector, package patching, deploy and teardown steps.

The rApp is the one component the runner does not ``helm install`` itself: it
builds a CSAR and hands it to the Non-Rt RIC rAppManager.  So what has to hold is
that the *package* carries this cluster's addresses (registry, ChartMuseum) and
that the step only ever drives the rApp's own lifecycle tool.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
import yaml

from runner import addressing, config
from runner.errors import StepError
from runner.images import image_builds
from runner.render import rapps as rapps_render
from runner.render import render_all
from runner.render import xapps as xapps_render
from runner.steps import (
    Command,
    DeployPlan,
    Step,
    build_deploy,
    build_destroy,
    execute,
)
from tests.conftest import reference_config


def _plan(**extra) -> addressing.AddressPlan:
    raw = reference_config()
    raw.update(extra)
    return addressing.build(config.parse(raw))


def _rapps_plan(**cluster) -> addressing.AddressPlan:
    raw = reference_config()
    raw["cluster"].update(cluster)
    raw["rapps"] = ["slicing"]
    return addressing.build(config.parse(raw))


def _entry(**cluster) -> dict:
    return rapps_render.render(_rapps_plan(**cluster))["slicing"]


def _patched(entry: dict, suffix: str) -> str:
    for path, content in entry["files"].items():
        if path.endswith(suffix):
            return content
    raise AssertionError(f"no patched file ending in {suffix}: {sorted(entry['files'])}")


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #


def test_rapps_are_listed_in_order() -> None:
    assert _plan(rapps=["slicing"]).testbed.rapps == ("slicing",)


def test_no_rapps_is_the_default() -> None:
    assert _plan().testbed.rapps == ()


def test_an_unsupported_rapp_is_refused_with_the_supported_list() -> None:
    with pytest.raises(config.ConfigError) as excinfo:
        _plan(rapps=["energysaving"])
    message = str(excinfo.value)
    assert "unsupported rApp" in message
    assert "slicing" in message


def test_a_rapp_listed_twice_is_refused() -> None:
    with pytest.raises(config.ConfigError) as excinfo:
        _plan(rapps=["slicing", "slicing"])
    assert "listed twice" in str(excinfo.value)


def test_the_chartmuseum_port_is_validated() -> None:
    raw = reference_config()
    raw["cluster"]["chartmuseum_port"] = 70000
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "cluster.chartmuseum_port" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# the package
# --------------------------------------------------------------------------- #


def test_the_chart_pulls_from_this_cluster_registry() -> None:
    entry = _entry()
    values = yaml.safe_load(_patched(entry, "values.yaml"))

    assert entry["image"] == "192.0.2.10:32000/rapp-slicing:1.0"
    assert values["image"]["repository"] == "192.0.2.10:32000/rapp-slicing"
    assert values["image"]["tag"] == "1.0"


def test_the_descriptor_and_the_acm_instance_point_at_this_chartmuseum() -> None:
    entry = _entry()
    portal = "http://192.0.2.10:32085"
    asd = yaml.safe_load(_patched(entry, "asd.yaml"))
    artifact = asd["topology_template"]["node_templates"][
        "applicationServiceDescriptor"
    ]["artifacts"]["slicing-rapp"]

    assert artifact["properties"]["target_server_uri"] == f"{portal}/api/charts"
    # The rAppManager resolves the repository KIND from this, not from the URL.
    assert artifact["properties"]["target_server"] == "chartmuseum"

    instance = json.loads(_patched(entry, "k8s-instance.json"))
    chart = next(iter(instance["elements"].values()))["properties"]["chart"]
    assert chart["namespace"] == rapps_render.RAPP_NAMESPACE
    assert chart["repository"]["address"] == portal
    assert chart["chartId"] == {"name": "slicing-rapp", "version": entry["version"]}


def test_the_artifact_name_is_the_archive_helm_will_package() -> None:
    """`generate.sh` runs `helm package`, which names the archive after the chart.

    A descriptor pointing at any other file is a package that primes but cannot
    be deployed, with the mismatch only visible in the ACM's log.
    """
    entry = _entry()
    asd = yaml.safe_load(_patched(entry, "asd.yaml"))
    artifact = asd["topology_template"]["node_templates"][
        "applicationServiceDescriptor"
    ]["artifacts"]["slicing-rapp"]

    assert artifact["file"] == (
        f"Artifacts/Deployment/HELM/{entry['chart']}-{entry['version']}.tgz"
    )


def test_another_chartmuseum_port_moves_every_address() -> None:
    entry = _entry(chartmuseum_port=32090)
    portal = "http://192.0.2.10:32090"

    assert entry["chartmuseum"] == portal
    asd = yaml.safe_load(_patched(entry, "asd.yaml"))
    artifact = asd["topology_template"]["node_templates"][
        "applicationServiceDescriptor"
    ]["artifacts"]["slicing-rapp"]
    assert artifact["properties"]["target_server_uri"] == f"{portal}/api/charts"
    instance = json.loads(_patched(entry, "k8s-instance.json"))
    chart = next(iter(instance["elements"].values()))["properties"]["chart"]
    assert chart["repository"]["address"] == portal


def test_the_manifest_is_rendered() -> None:
    rendered = render_all(_rapps_plan())
    assert "rapps/manifest.json" in rendered
    assert rendered["rapps/manifest.json"]["slicing"]["rapp_id"] == "rapp-slicing"


def test_no_manifest_without_rapps() -> None:
    assert "rapps/manifest.json" not in render_all(_plan())


def test_the_rapp_gate_follows_the_configured_rapps() -> None:
    """The ops loop must not gate on a Deployment the ACM never created.

    `chain-rapp` tests `rappGate`, but the parameter has to be rendered from
    `rapps` for that to mean anything: left at the template's hand-written
    "false", a scenario WITH an rApp would never have its A1 path checked.
    """
    from runner.render import argo as argo_render

    def parameters(plan) -> dict:
        document = yaml.safe_load(argo_render.render_workflow_template(plan))
        return {
            entry["name"]: entry.get("value")
            for entry in document["spec"]["arguments"]["parameters"]
        }

    assert parameters(_rapps_plan())["rappGate"] == "true"
    assert parameters(_plan())["rappGate"] == "false"


def test_the_element_uuid_is_derived_not_the_template_constant() -> None:
    """The ACM keys elements by a CLUSTER-wide UUID.

    The rApp template shares its element id with every other rApp generated from
    the same demo package; the second one to deploy is refused with "UUID already
    used" (observed against the live rapp-hello-world).  The id must therefore be
    derived per rApp -- and deterministically, so a re-render does not churn.
    """
    instance = json.loads(_patched(_entry(), "k8s-instance.json"))
    ids = [element["id"] for element in instance["elements"].values()]

    assert list(instance["elements"]) == ids, "key and id must stay in step"
    assert "d7be552e-bcc5-4478-b64d-797dbaec8f55" not in ids
    for element_id in ids:
        uuid.UUID(element_id)  # still a real UUID

    # Stable across renders: the same rApp keeps the same ids.
    again = json.loads(_patched(_entry(), "k8s-instance.json"))
    assert again["elements"] == instance["elements"]


# --------------------------------------------------------------------------- #
# staging
# --------------------------------------------------------------------------- #


def test_staging_writes_the_patched_files_into_a_copy(tmp_path) -> None:
    entry = _entry()
    stage = rapps_render.stage(entry, tmp_path)

    assert stage == tmp_path / "rapps" / "slicing"
    # The lifecycle tool travels with the copy: the step runs it from there.
    assert (stage / "rappctl").exists()
    assert (stage / "generate.sh").exists()
    # The source tree is not the target: the submodule stays pristine.
    assert not (stage / ".git").exists()
    values = yaml.safe_load((stage / entry["package"] / "Artifacts/Deployment/HELM/"
                             "slicing-rapp-chart/values.yaml").read_text())
    assert values["image"]["repository"] == "192.0.2.10:32000/rapp-slicing"


def test_restaging_keeps_the_lifecycle_state(tmp_path) -> None:
    """`.rappctl-state` holds the instance id, and only this directory has it."""
    entry = _entry()
    stage = rapps_render.stage(entry, tmp_path)
    state = stage / ".rappctl-state"
    state.write_text("instance_id=inst-1\n")

    rapps_render.stage(entry, tmp_path)

    assert state.read_text() == "instance_id=inst-1\n"
    assert rapps_render.state_value(entry, tmp_path, "instance_id") == "inst-1"


# --------------------------------------------------------------------------- #
# images
# --------------------------------------------------------------------------- #


def test_the_rapp_image_is_built_from_its_repository() -> None:
    plan = _rapps_plan()
    entry = rapps_render.render(plan)["slicing"]

    builds = {build.reference: build for build in image_builds(plan)}

    assert entry["image"] in builds
    assert builds[entry["image"]].context == Path(entry["source"])


def test_no_rapp_image_without_rapps() -> None:
    plan = _plan()
    assert all("rapp-slicing" not in build.reference for build in image_builds(plan))


# --------------------------------------------------------------------------- #
# steps
# --------------------------------------------------------------------------- #


def _deploy(plan, tmp_path):
    return build_deploy(
        plan,
        tmp_path,
        descriptors=xapps_render.render(plan),
        rapps_manifest=rapps_render.render(plan),
        rappmanager_url=MANAGER_URL,
    )


#: What `preflight.resolve_rappmanager` derives on the live cluster: the
#: rAppManager Service is a NodePort, and its name varies per install.
MANAGER_URL = "http://192.0.2.10:31292"


def test_the_rapp_step_runs_after_the_xapps_and_before_argo(tmp_path) -> None:
    plan = _rapps_plan()
    names = _deploy(plan, tmp_path).step_names()

    assert names.index("xapps") < names.index("rapps") < names.index("argo")


def test_the_rapp_step_uninstalls_then_packages_and_deploys(tmp_path) -> None:
    plan = _rapps_plan()
    step = next(s for s in _deploy(plan, tmp_path).steps if s.name == "rapps")

    uninstall, absent, install, ready = step.commands
    assert "uninstall" in uninstall.argv
    # A first deploy has nothing to remove: that must not fail the step.  It is
    # also what frees the ACM instance an earlier failed deploy left behind.
    assert uninstall.ignore_failure
    # The guard turns "maybe uninstalled" into "verified absent", because
    # rappctl's uninstall aborts at UNDEPLOY when the previous deploy failed.
    assert "DEPRIME" in " ".join(absent.argv)
    assert not absent.ignore_failure, "a package that cannot be removed must fail loudly"
    assert "install" in install.argv
    assert "--rapp-id" in install.argv and "rapp-slicing" in install.argv
    # `--wait` greps for a `status` field while the API answers `state`, so it
    # times out even on success; readiness is checked on the Deployment instead.
    assert "--wait" not in install.argv
    assert "rollout status" in " ".join(ready.argv)
    assert "slicing-rapp" in ready.argv
    # The manager URL is resolved from its NodePort and passed explicitly: the
    # tool's own discovery looks for a Service named `rappmanager-exposed`, which
    # a `rappmanager` install does not have.
    assert install.argv[install.argv.index("--base-url") + 1] == MANAGER_URL
    assert uninstall.argv[uninstall.argv.index("--base-url") + 1] == MANAGER_URL
    # The manager URL is discovered from its NodePort; only the host is ours.
    for command in (uninstall, install):
        assert command.env["RAPP_MANAGER_HOST"] == "192.0.2.10"
        assert str(command.cwd).endswith("rapps/slicing")
        assert (Path(str(command.cwd)) / "rappctl").exists()


def test_without_a_resolved_manager_the_tool_discovers_it(tmp_path) -> None:
    """Offline `plan` must still render; rappctl then falls back to its own search."""
    plan = _rapps_plan()
    deploy = build_deploy(
        plan,
        tmp_path,
        descriptors=xapps_render.render(plan),
        rapps_manifest=rapps_render.render(plan),
    )
    step = next(s for s in deploy.steps if s.name == "rapps")
    for command in step.commands:
        assert "--base-url" not in command.argv
    # Without a resolved manager the absence guard cannot run: only the two
    # rappctl calls remain (plus the readiness wait).
    assert len(step.commands) == 3


def test_the_rapp_is_torn_down_before_the_xapp_that_consumes_it(tmp_path) -> None:
    plan = _rapps_plan()
    destroyed = [s.name for s in build_destroy(plan, tmp_path).steps]

    assert "rapp-slicing" in destroyed
    assert destroyed.index("rapp-slicing") < destroyed.index("xapp-kpm")


def test_the_teardown_passes_the_recorded_instance_id(tmp_path) -> None:
    plan = _rapps_plan()
    # What an earlier `apply` left behind: without it the rAppManager refuses to
    # delete an rApp that still has a live instance.
    state = tmp_path / "rapps" / "slicing" / ".rappctl-state"
    state.parent.mkdir(parents=True)
    state.write_text("instance_id=inst-42\n")

    step = next(s for s in build_destroy(plan, tmp_path, rappmanager_url=MANAGER_URL).steps
                if s.name == "rapp-slicing")

    argv = step.commands[0].argv
    assert "--instance-id" in argv
    assert argv[argv.index("--instance-id") + 1] == "inst-42"
    assert step.commands[0].ignore_failure
    # The teardown also verifies the package is gone, using the same instance id.
    guard = step.commands[1].argv
    assert guard[-1] == "inst-42"
    assert guard[-2] == "rapp-slicing"


def test_the_teardown_uses_the_resolved_manager_url(tmp_path) -> None:
    plan = _rapps_plan()
    step = next(s for s in build_destroy(plan, tmp_path, rappmanager_url=MANAGER_URL).steps
                if s.name == "rapp-slicing")

    argv = step.commands[0].argv
    assert argv[argv.index("--base-url") + 1] == MANAGER_URL


# --------------------------------------------------------------------------- #
# the ACM prime race
# --------------------------------------------------------------------------- #


def test_the_install_is_retried_because_the_acm_prime_is_async(tmp_path) -> None:
    """The rAppManager creates the instance while the ACM is still PRIMING.

    The ACM answers 400 `ServiceTemplate.state "PRIMING" INVALID` about a second
    before the participants ack the prime.  `rappctl` resumes from its state
    file, so retrying the same command continues at the deploy instead of
    re-uploading the package.
    """
    plan = _rapps_plan()
    step = next(s for s in _deploy(plan, tmp_path).steps if s.name == "rapps")
    # uninstall, absence guard, install, readiness wait.
    uninstall, _, install, _ = step.commands

    assert install.retries >= 1
    assert install.retry_delay > 0
    # The uninstall must NOT be retried: it is not resumable work we want twice.
    assert uninstall.retries == 0


class _FlakyRunner:
    dry_run = False

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def run(self, argv, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise StepError("400 Bad Request")
        return None


def _one_command_plan(retries: int) -> DeployPlan:
    step = Step(
        name="rapps",
        title="rApps",
        commands=(
            Command(argv=("rappctl", "install"), retries=retries, retry_delay=0),
        ),
    )
    return DeployPlan(steps=(step,))


def test_execute_retries_a_failing_command() -> None:
    sh = _FlakyRunner(failures=2)
    execute(_one_command_plan(retries=2), sh)
    assert sh.calls == 3


def test_execute_gives_up_after_the_retry_budget() -> None:
    sh = _FlakyRunner(failures=5)
    with pytest.raises(StepError) as excinfo:
        execute(_one_command_plan(retries=2), sh)
    assert "[rapps]" in str(excinfo.value)
    assert sh.calls == 3
