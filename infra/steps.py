"""The install plan: an ordered list of steps, and the code that runs them.

Ordering is a literal sequence with the reasons in comments, not a dependency
graph -- same as ``runner/steps.py``.  The one structural addition here is that a
step may carry an ``action`` instead of (or as well as) static commands, because
placement has to read live state: the labels a node already has, the workloads a
namespace already contains, whether an image is already in the repository.

``Step.commands`` stays declarative so ``plan`` can print exactly what ``apply``
will run; an ``action`` that also wants to run those commands calls
:func:`run_commands`, so the two can never drift.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import placement, ssh
from .config import Infra
from .errors import ConfigError, StepError
from .sh import Runner

REPO = Path(__file__).resolve().parents[1]
KUBESPRAY = REPO / "k8s" / "kubespray"
RICS = REPO / "rics"
MCP_MANIFESTS = REPO / "k8s" / "mcp-server"

HELM_TIMEOUT = "25m"
#: InfluxDB pulls its image on a cold node and then runs setup; 25m is enough.
INFLUX_TIMEOUT = "25m"
#: ONAP + nonrtric pull ~30 images from nexus3.o-ran-sc.org; quay.io throughput
#: measured on this site was ~100 KB/s, so the wait has to be generous.
RIC_INSTALL_TIMEOUT = "90m"
#: A 14B AWQ model is ~8 GB of weights; the Deployment is not Ready until the
#: download job has finished.
VLLM_TIMEOUT = "60m"

CHARTMUSEUM_NAMESPACE = "registry"
MCP_CHART = "oci://ghcr.io/containers/charts/kubernetes-mcp-server"


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    note: str = ""
    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    ignore_failure: bool = False

    def printable(self) -> str:
        return " ".join(self.argv)


@dataclass(frozen=True)
class Step:
    name: str
    title: str
    commands: tuple[Command, ...] = ()
    #: Replaces command execution.  Signature: ``action(sh, step)``.
    action: Callable[[Runner, "Step"], None] | None = None
    warning: str | None = None


@dataclass(frozen=True)
class InstallPlan:
    steps: tuple[Step, ...]
    warnings: tuple[str, ...] = ()

    def step_names(self) -> list[str]:
        return [step.name for step in self.steps]


#: One line per step saying what it actually does.  Printed before the step runs
#: so that a long install explains itself instead of scrolling silently.
STEP_DETAILS: dict[str, str] = {
    "bootstrap": "kubespray's own virtualenv and pin, in infra/generated/<cluster>/venv",
    "cluster": "kubespray cluster.yml on every declared node (the long one)",
    "kubeconfig": "fetch the admin kubeconfig and point it at cluster.api_address",
    "storage": "the local-storage StorageClass the near-RT RIC volumes need",
    "placement": "label the nodes each component may run on",
    "registry": "the in-cluster registry kubespray deployed (images are pulled from it)",
    "chartmuseum": "ChartMuseum, the Helm repo both RICs pull their charts from",
    "chartmuseum-seed": "publish ric-common into that repo (the RIC installer needs it)",
    "mcp-server": "the Kubernetes MCP server",
    "influxdb": "InfluxDB 2, the kpi buckets, and the ka6g-platform ConfigMap",
    "near_rt_ric": "ric-plt (ricplt/ricinfra/ricxapp/ricaux) plus the A1 policy type",
    "non_rt_ric": "ONAP + nonrtric + SMO, pre-wired to the near-RT RIC's A1 mediator",
    "gpu-operator": "the NVIDIA GPU operator (driver, toolkit, NFD)",
    "verify": "read the live cluster back and print what ended up running",
}

#: What to look at when a step fails.  The single most useful line in the whole
#: install, because the interesting error is usually several layers down.
STEP_HINTS: dict[str, str] = {
    "cluster": (
        "if it stops at the CNI step with an etcd timeout the disk cannot fsync "
        "(journalctl -u etcd on the control plane); a re-run is safe"
    ),
    "chartmuseum-seed": (
        "the RIC installer cannot start without ric-common; re-run "
        "`apply --only chartmuseum-seed`"
    ),
    "near_rt_ric": (
        "check `kubectl -n ricplt get pods` and the A1 mediator's log; the policy "
        "type Job must run after the placement rollout"
    ),
    "non_rt_ric": (
        "the real helm errors are swallowed by the ONAP deploy plugin; read "
        "~/.local/share/helm/plugins/deploy/cache/onap/logs/<release>.log"
    ),
    "verify": "nothing was changed by this step; it only reads",
}

#: Fallback for any step without its own hint.
DEFAULT_HINT = "see `9. Troubleshooting` in infra/README.md"


@dataclass(frozen=True)
class Paths:
    """Where the installer keeps its own state for one cluster."""

    generated: Path
    inventory: Path

    @property
    def kubeconfig(self) -> Path:
        return self.generated / "kubeconfig"

    @property
    def helm(self) -> Path:
        return self.generated / "helm"

    @property
    def venv(self) -> Path:
        return self.generated / "venv"

    @property
    def charts(self) -> Path:
        return self.generated / "charts"

    def env(self) -> dict[str, str]:
        """The scoping that keeps the live cluster out of reach.

        Every helm command uses repositories/caches/plugins under
        ``generated/<name>/helm``, so the operator's ``~/.config/helm`` (which on
        this site points `local` at the LIVE ChartMuseum) is never touched.

        ``HELM_REPOSITORY_CACHE`` is deliberately ``$HELM_CACHE_HOME/repository``
        -- Helm's own default relationship.  ``helm cm-push <chart> <repo-name>``
        (used by `rics/non-rt-ric/scripts/pre-install.sh`) opens
        ``$HELM_CACHE_HOME/repository/<name>-index.yaml``; pointing the two at
        unrelated directories makes that file missing and the push fails with a
        bare "no such file or directory".
        """
        return {
            "KUBECONFIG": str(self.kubeconfig),
            "HELM_REPOSITORY_CONFIG": str(self.helm / "repositories.yaml"),
            "HELM_CACHE_HOME": str(self.helm),
            "HELM_REPOSITORY_CACHE": str(self.helm / "repository"),
            "HELM_CONFIG_HOME": str(self.helm / "config"),
            "HELM_DATA_HOME": str(self.helm / "data"),
            "HELM_PLUGINS": str(self.helm / "data" / "plugins"),
        }


def outdir_default(infra: Infra) -> Path:
    return REPO / "infra" / "generated" / infra.cluster.name


def make_paths(infra: Infra, outdir: Path | None = None) -> Paths:
    return Paths(
        generated=(outdir or outdir_default(infra)),
        inventory=infra.cluster.inventory_dir,
    )


# --------------------------------------------------------------------------- #
# Building the plan
# --------------------------------------------------------------------------- #


def build_install(
    infra: Infra,
    desired: Mapping[str, Any],
    paths: Paths,
    *,
    only: Sequence[str] | None = None,
) -> InstallPlan:
    components = infra.components
    steps: list[Step] = []

    steps.append(_bootstrap(infra, paths))
    steps.append(_cluster_step(infra, paths))
    steps.append(_kubeconfig_step(infra, paths))
    steps.append(_storage_step(paths))
    steps.append(_placement_step(infra, desired))

    if components.chartmuseum.enabled:
        steps.append(_registry_step(infra))
        steps.append(_chartmuseum_step(infra, paths))
        steps.append(_chartmuseum_seed_step(infra, paths))

    if components.mcp_server.enabled:
        steps.append(_mcp_step(infra, paths))

    if components.influxdb.enabled:
        steps.append(_influx_step(infra, paths))

    if components.near_rt_ric.enabled:
        steps.append(_ric_step(infra, desired, paths, "near_rt_ric"))

    if components.non_rt_ric.enabled:
        steps.append(_ric_step(infra, desired, paths, "non_rt_ric"))

    if components.gpu_operator.enabled:
        steps.append(_gpu_step(infra, paths))

    for instance in components.vllm:
        steps.append(_vllm_step(infra, desired, paths, instance))

    steps.append(_verify_step(infra, desired))

    return InstallPlan(steps=tuple(steps), warnings=infra.warnings)


def build_destroy(infra: Infra, paths: Paths, *, force: bool = False) -> InstallPlan:
    """Teardown, in reverse.  Data-bearing things need ``force``."""
    components = infra.components
    steps: list[Step] = []

    for instance in reversed(components.vllm):
        commands = [
            Command(
                argv=_helm("uninstall", instance.name, "-n", instance.namespace),
                ignore_failure=True,
            )
        ]
        if force:
            # The namespace holds the model PVC; without --force it is kept so a
            # re-install does not have to download the weights again.
            commands.append(
                Command(
                    argv=("kubectl", "delete", "namespace", instance.namespace, "--ignore-not-found"),
                    ignore_failure=True,
                )
            )
        steps.append(
            Step(
                name=f"vllm-{instance.name}",
                title=f"uninstall vLLM instance {instance.name}",
                commands=tuple(commands),
                warning=None
                if force
                else "the model volume is kept (use --force to delete the namespace)",
            )
        )

    if components.gpu_operator.enabled:
        steps.append(
            Step(
                name="gpu-operator",
                title="uninstall the NVIDIA GPU operator",
                commands=(
                    Command(
                        argv=_helm("uninstall", "gpu-operator", "-n", "gpu-operator"),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    for name, script in (
        ("non_rt_ric", RICS / "non-rt-ric" / "scripts" / "uninstall.sh"),
        ("near_rt_ric", RICS / "near-rt-ric" / "uninstall.sh"),
    ):
        if getattr(components, name).enabled:
            steps.append(
                Step(
                    name=name,
                    title=f"uninstall {name.replace('_', '-')}",
                    commands=(
                        Command(argv=("bash", str(script)), cwd=REPO, ignore_failure=True),
                    ),
                )
            )

    if components.influxdb.enabled:
        steps.append(
            Step(
                name="influxdb",
                title="uninstall InfluxDB (namespace and data kept)",
                commands=(
                    Command(
                        argv=_helm("uninstall", "influxdb2", "-n", "database"),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    if components.mcp_server.enabled:
        steps.append(
            Step(
                name="mcp-server",
                title="uninstall the MCP server",
                commands=(
                    Command(
                        argv=_helm(
                            "uninstall", "kubernetes-mcp-server", "-n", "kubernetes-mcp-server"
                        ),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    if components.chartmuseum.enabled:
        steps.append(
            Step(
                name="chartmuseum",
                title="delete ChartMuseum (PVC kept)",
                commands=(
                    Command(
                        argv=(
                            "kubectl",
                            "delete",
                            "-f",
                            str(paths.generated / "chartmuseum" / "manifest.yaml"),
                            "--ignore-not-found",
                        ),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    steps.append(_reset_step(infra, paths, force=force))
    return InstallPlan(steps=tuple(steps), warnings=infra.warnings)


def _select(plan: InstallPlan, only: Sequence[str] | None) -> tuple[Step, ...]:
    if not only:
        return plan.steps
    known = set(plan.step_names())
    unknown = [name for name in only if name not in known]
    if unknown:
        raise ConfigError(
            f"--only: unknown step(s) {', '.join(unknown)}. "
            f"Available: {', '.join(plan.step_names())}."
        )
    return tuple(step for step in plan.steps if step.name in set(only))


def execute(
    sh: Runner,
    plan: InstallPlan,
    *,
    confirm: bool = True,
    only: Sequence[str] | None = None,
) -> None:
    steps = _select(plan, only)

    for warning in plan.warnings:
        print(f"  WARNING: {warning}")

    if confirm and not sh.dry_run:
        print(f"\nAbout to execute {len(steps)} step(s): "
              + ", ".join(step.name for step in steps) + "\n")
        answer = input("Continue? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            raise StepError("aborted by the user")

    for index, step in enumerate(steps, start=1):
        total = len(steps)
        print(f"\n=== [{index}/{total}] {step.name}: {step.title} ===", flush=True)
        detail = STEP_DETAILS.get(step.name)
        if detail:
            print(f"    {detail}", flush=True)
        if step.warning:
            print(f"    WARNING: {step.warning}", flush=True)
        started = time.monotonic()
        try:
            if step.action is not None:
                step.action(sh, step)
            else:
                run_commands(sh, step.commands)
        except StepError as exc:
            elapsed = time.monotonic() - started
            print(
                f"\n    FAILED [{index}/{total}] {step.name} after {_duration(elapsed)}\n"
                f"    what:  {step.title}\n"
                f"    error: {exc}\n"
                f"    check: {STEP_HINTS.get(step.name, DEFAULT_HINT)}",
                file=sys.stderr,
            )
            raise StepError(f"[{step.name}] {exc}") from exc
        print(f"    ok {step.name} in {_duration(time.monotonic() - started)}", flush=True)


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}m{seconds:02d}s"


def run_commands(sh: Runner, commands: Sequence[Command]) -> None:
    for command in commands:
        sh.run(
            command.argv,
            note=command.note or None,
            check=not command.ignore_failure,
            env=command.env or None,
            cwd=command.cwd,
        )


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #


def _bootstrap(infra: Infra, paths: Paths) -> Step:
    requirements = KUBESPRAY / "requirements.txt"
    commands = (
        Command(argv=(sys.executable, "-m", "venv", str(paths.venv)), note="kubespray venv"),
        Command(
            argv=(str(paths.venv / "bin" / "pip"), "install", "--upgrade", "pip", "--quiet")
        ),
        Command(
            argv=(
                str(paths.venv / "bin" / "pip"),
                "install",
                "-r",
                str(requirements),
                "--quiet",
            ),
            note="ansible for the pinned kubespray",
        ),
    )
    return Step(
        name="bootstrap",
        title="create the kubespray virtualenv and install its requirements",
        commands=commands,
    )


def _cluster_step(infra: Infra, paths: Paths) -> Step:
    command = Command(
        argv=(
            ssh.ansible_playbook(infra, paths.generated),
            "-i",
            str(paths.inventory),
            "cluster.yml",
            "-b",
        ),
        cwd=KUBESPRAY,
        note="kubespray: this can take 30-60 minutes on fresh machines",
    )
    return Step(name="cluster", title="create the Kubernetes cluster", commands=(command,))


def _kubeconfig_step(infra: Infra, paths: Paths) -> Step:
    def action(sh: Runner, step: Step) -> None:
        path = ssh.fetch_admin_conf(sh, infra, paths.generated, paths.inventory)
        if sh.dry_run:
            return
        ssh.retarget_kubeconfig(
            path,
            infra.cluster.name,
            f"https://{infra.cluster.api_address}:6443",
            origin=infra.control_plane.name,
        )
        print(f"kubeconfig: {path} (context {infra.cluster.name})")

    return Step(
        name="kubeconfig",
        title="fetch the admin kubeconfig and point it at cluster.api_address",
        action=action,
    )


def _storage_step(paths: Paths) -> Step:
    manifest = paths.generated / "storage" / "local-storage-class.yaml"
    return Step(
        name="storage",
        title="declare the local-storage StorageClass the RIC volumes need",
        commands=(Command(argv=("kubectl", "apply", "-f", str(manifest))),),
    )


def _placement_step(infra: Infra, desired: Mapping[str, Any]) -> Step:
    def action(sh: Runner, step: Step) -> None:
        # A killed install leaves its `ka6g.io/install-target` taints behind;
        # clear them before anything is scheduled, not just before the RIC.
        placement.clear_taints(sh, infra)
        placement.apply_labels(sh, infra, desired)

    return Step(
        name="placement",
        title="label the nodes each component is allowed to run on",
        action=action,
    )


def _registry_step(infra: Infra) -> Step:
    url = f"http://{infra.registry_endpoint}/v2/"

    def action(sh: Runner, step: Step) -> None:
        _poll(
            sh,
            ["kubectl", "-n", CHARTMUSEUM_NAMESPACE, "get", "rs", "registry",
             "-o", "jsonpath={.status.readyReplicas}"],
            lambda out: out.strip() not in ("", "0"),
            timeout=300,
            note="waiting for the kubespray registry ReplicaSet",
        )
        _poll_ok(sh, ["curl", "-sf", "--max-time", "5", url], timeout=300, note=f"waiting for {url}")

    return Step(
        name="registry",
        title=f"wait for the in-cluster registry on {infra.registry_endpoint}",
        action=action,
    )


def _chartmuseum_step(infra: Infra, paths: Paths) -> Step:
    manifest = paths.generated / "chartmuseum" / "manifest.yaml"
    return Step(
        name="chartmuseum",
        title=f"deploy ChartMuseum on port {infra.components.chartmuseum.node_port}",
        commands=(
            Command(argv=("kubectl", "apply", "-f", str(manifest))),
            Command(
                argv=(
                    "kubectl", "-n", CHARTMUSEUM_NAMESPACE, "rollout", "status",
                    "deployment/chartmuseum", "--timeout=300s",
                )
            ),
        ),
    )


def _chartmuseum_seed_step(infra: Infra, paths: Paths) -> Step:
    """Push `ric-common` into the local repository.

    The official RIC installer hard-fails with "Can't locate the ric-common helm
    package in the local repo" and does not say how to fix it.  This is how.
    """
    chart_dir = RICS / "near-rt-ric" / "ric-dep" / "ric-common" / "Common-Template" / "helm" / "ric-common"

    def action(sh: Runner, step: Step) -> None:
        run_commands(sh, step.commands[:2])
        # The plugin is checked BEFORE the "already present" shortcut: a
        # ChartMuseum that already holds ric-common still needs cm-push locally,
        # and `rics/non-rt-ric/scripts/pre-install.sh` aborts with "required Helm
        # plugin not found: cm-push" (it pushes Strimzi itself).
        _ensure_helm_plugin(sh, "cm-push", "https://github.com/chartmuseum/helm-push")
        # `helm search repo` exits 0 with "No results found" -- checking the exit
        # code alone silently skips the push on an empty ChartMuseum, and the RIC
        # installer then fails with "Can't locate the ric-common helm package".
        if not sh.dry_run:
            found = sh.capture(
                ["helm", "search", "repo", "local/ric-common", "--version", "3.3.2", "-o", "json"],
                check=False,
            )
            if found.strip() not in ("", "[]"):
                print("local/ric-common 3.3.2 already present")
                return
        if not sh.dry_run and not chart_dir.exists():
            raise StepError(
                f"{chart_dir}: not found. Initialise the ric-dep submodule "
                "(git submodule update --init rics/near-rt-ric/ric-dep)."
            )
        paths.charts.mkdir(parents=True, exist_ok=True)
        sh.run(["helm", "package", str(chart_dir), "-d", str(paths.charts)])
        package = max(paths.charts.glob("ric-common-*.tgz"), default=None) if not sh.dry_run else None
        target = str(package) if package else str(paths.charts / "ric-common-3.3.2.tgz")
        # URL form, not the repo name: `helm cm-push <chart> <repo-name>` reads the
        # Helm v2 cache file ($HELM_CACHE_HOME/repository/<name>-index.yaml), which
        # a scoped Helm 3 environment never writes -- it fails with "no such file"
        # even though `helm repo list` shows the repo.
        sh.run(
            ["helm", "cm-push", target, infra.chartmuseum_endpoint, "--force"],
            note="push ric-common into ChartMuseum",
        )
        sh.run(["helm", "repo", "update", "local"])

    return Step(
        name="chartmuseum-seed",
        title="add the `local` repository and push ric-common 3.3.2 into it",
        commands=(
            Command(
                argv=("helm", "repo", "add", "local", infra.chartmuseum_endpoint, "--force-update")
            ),
            Command(argv=("helm", "repo", "update", "local")),
        ),
        action=action,
    )


def _mcp_step(infra: Infra, paths: Paths) -> Step:
    mcp = infra.components.mcp_server
    values = paths.generated / "mcp-server" / "values.yaml"
    argv = [
        "helm", "upgrade", "--install", "kubernetes-mcp-server", MCP_CHART,
        "-n", "kubernetes-mcp-server", "--create-namespace",
        "-f", str(values), "--wait", "--timeout", HELM_TIMEOUT,
    ]
    if mcp.chart_version:
        argv += ["--version", mcp.chart_version]

    def action(sh: Runner, step: Step) -> None:
        run_commands(sh, step.commands)
        # The namespace-scoped Role is only meaningful once the scenario has
        # created `ran`; applying it earlier fails on a missing namespace.
        if not sh.dry_run and sh.ok(["kubectl", "get", "namespace", "ran"]):
            sh.run(
                ["kubectl", "apply", "-f", str(MCP_MANIFESTS / "mcp-ran-readonly-rbac.yaml")],
                check=False,
            )

    return Step(
        name="mcp-server",
        title="install the Kubernetes MCP server (read-only, core toolset)",
        commands=(
            Command(argv=tuple(argv)),
            Command(
                argv=("kubectl", "apply", "-f", str(MCP_MANIFESTS / "mcp-cluster-reader.yaml"))
            ),
        ),
        action=action,
    )


def _influx_step(infra: Infra, paths: Paths) -> Step:
    values = paths.generated / "influxdb" / "values.yaml"
    platform = paths.generated / "platform" / "ka6g-platform.yaml"

    def action(sh: Runner, step: Step) -> None:
        run_commands(sh, step.commands)
        _create_influx_buckets(sh, infra)
        sh.run(["kubectl", "apply", "-f", str(platform)])

    return Step(
        name="influxdb",
        title="install InfluxDB 2, create the metrics buckets, publish the platform contract",
        commands=(
            Command(
                argv=("helm", "repo", "add", "influxdata", "https://helm.influxdata.com",
                      "--force-update")
            ),
            Command(argv=("helm", "repo", "update", "influxdata")),
            Command(
                argv=(
                    "helm", "upgrade", "--install", "influxdb2", "influxdata/influxdb2",
                    "-n", "database", "--create-namespace",
                    "-f", str(values), "--wait", "--timeout", INFLUX_TIMEOUT,
                )
            ),
            Command(
                argv=(
                    "kubectl", "-n", "database", "rollout", "status",
                    "statefulset/influxdb2", "--timeout=300s",
                )
            ),
        ),
        action=action,
    )


def _create_influx_buckets(sh: Runner, infra: Infra) -> None:
    """Create the metrics buckets once the server is up (idempotent).

    Not the chart's `initScripts`: those run during the entrypoint's setup phase,
    when the real server has not bound 8086 yet, so the script fails and the
    container crash-loops (wiping its engine directory each retry).
    """
    influx = infra.components.influxdb
    pod = sh.capture(
        ["kubectl", "-n", "database", "get", "pods", "-l", "app.kubernetes.io/name=influxdb2",
         "-o", "jsonpath={.items[0].metadata.name}"],
        check=False,
    )
    if not pod:
        return

    def influxctl(*args: str) -> list[str]:
        return [
            "kubectl", "-n", "database", "exec", pod, "--",
            "influx", *args,
            "--host", "http://127.0.0.1:8086",
            "--org", influx.org,
            "--token", influx.token,
        ]

    for bucket in influx.buckets:
        existing = sh.capture(influxctl("bucket", "list", "--name", bucket, "-o", "json"), check=False)
        if f'"name": "{bucket}"' in existing or f'"name":"{bucket}"' in existing:
            continue
        sh.run(
            influxctl("bucket", "create", "--name", bucket, "--retention", influx.retention),
            check=False,
        )


#: `scripts/install.sh` copies `overrides/ka6g-flavour` into `it-dep` and applies
#: these two patches, then puts everything back from an EXIT trap.
NON_RT_RIC_PATCHES = ("scripts-layer-2.patch", "scripts-sub-scripts.patch")
NON_RT_RIC_OVERRIDE = "smo-install/helm-override/ka6g-flavour"


def _onap_is_deployed(sh: Runner) -> bool:
    """True when the non-RT RIC got its ONAP half, not just nonrtric+SMO.

    On a **fresh** cluster the ``onap-strimzi`` subchart is applied while the
    ``strimzi-kafka-operator`` release is still establishing its CRDs, so it fails
    with "ensure CRDs are installed first".  The ONAP deploy plugin redirects helm
    into a log file and ignores the exit code, and ``check_for_dep``'s ``exit 1``
    only leaves a subshell -- so ``install.sh`` still returns 0 while every
    remaining ONAP subchart is skipped.  The ``Kafka`` custom resource is the
    cheapest reliable witness that the ONAP half really got installed.
    """
    out = sh.capture(
        ["kubectl", "-n", "onap", "get", "kafka", "-o", "name"], check=False
    )
    return bool((out or "").strip())


def _install_non_rt_ric(sh: Runner, step: Step) -> None:
    """`install.sh`, retried once if the Strimzi/CRD race swallowed the ONAP half."""
    run_commands(sh, step.commands)
    if sh.dry_run or _onap_is_deployed(sh):
        return

    print(
        "    the ONAP half did not deploy: the onap-strimzi subchart raced the\n"
        "    Strimzi CRD install and the ONAP deploy plugin hides that error, so\n"
        "    install.sh reported success with the subcharts missing.  The CRDs are\n"
        "    established now, so installing the non-RT RIC again.",
        file=sys.stderr,
        flush=True,
    )
    _reset_non_rt_ric_worktree(sh)
    run_commands(sh, step.commands[-1:])  # install.sh only; charts are published
    if sh.dry_run or _onap_is_deployed(sh):
        return

    raise StepError(
        "the non-RT RIC installed without its ONAP half, twice. The per-subchart "
        "helm logs are in ~/.local/share/helm/plugins/deploy/cache/onap/logs/ -- "
        "read onap-strimzi.log first, it is the usual culprit."
    )


#: The A1 policy type has to be (re)created *after* the placement rollout.
#:
#: `near-rt-ric/install.sh` applies this Job before we patch the workloads, and the
#: patch rolls `statefulset-ricplt-dbaas-server`.  dbaas keeps the policy types in
#: its container filesystem -- the StatefulSet has no volume for them at all, not
#: even an emptyDir -- so the rollout silently wipes the type that was just
#: installed and the RIC ends up advertising none.  Re-applying the Job once the
#: rollout is done is what actually leaves the RIC with its policy type.
POLICY_MANIFEST = RICS / "near-rt-ric" / "policy-installer" / "job.yaml"
POLICY_JOB = "ka6g-a1-policy-types"
POLICY_JOB_TIMEOUT = "10m"
#: Wall-clock bound on the wait, a minute past the kubectl deadline.  Needed
#: because `kubectl wait` does not honour its own `--timeout` when the API
#: server refuses the watch: measured on the lab cluster, it was still blocked
#: 9 minutes after the deadline it had been given.
POLICY_JOB_DEADLINE = 11 * 60


def _policy_job_diagnosis(sh: Runner) -> str:
    """Why the Job never finished, quoting whatever the cluster said."""
    message = sh.capture(
        [
            "kubectl", "-n", "ricplt", "get", "pods",
            "-l", f"job-name={POLICY_JOB}",
            "-o", "jsonpath={.items[0].status.conditions[?(@.type=='PodScheduled')].message}",
        ],
        check=False,
    ).strip()
    if not message:
        return ""
    hint = ""
    if "untolerated taint" in message:
        hint = (
            f" -- the node is still carrying the installer's own "
            f"{placement.TAINT_KEY} taint, which a previous run left behind"
        )
    return f"{message}{hint}"


def _reapply_a1_policy_types(sh: Runner) -> None:
    if not POLICY_MANIFEST.is_file():
        return
    sh.run(
        ["kubectl", "-n", "ricplt", "delete", "job", POLICY_JOB, "--ignore-not-found"],
        note="the placement rollout recreates dbaas, which drops the policy types",
    )
    sh.run(["kubectl", "-n", "ricplt", "apply", "-f", str(POLICY_MANIFEST)])
    try:
        sh.run(
            [
                "kubectl", "-n", "ricplt", "wait", "--for=condition=complete",
                f"--timeout={POLICY_JOB_TIMEOUT}", f"job/{POLICY_JOB}",
            ],
            timeout=POLICY_JOB_DEADLINE,
        )
    except StepError as exc:
        # The bare kubectl error says nothing about *why* the pod never ran, and
        # that is the part a user needs.
        diagnosis = _policy_job_diagnosis(sh)
        raise StepError(diagnosis or str(exc)) from exc


def _reset_non_rt_ric_worktree(sh: Runner) -> None:
    """Undo what an interrupted non-RT RIC install leaves behind.

    The installer relies on a bash EXIT trap, so a step that is killed (Ctrl-C,
    the 90 min timeout, or a `pkill`) skips it and leaves the flavour copied
    into `it-dep` plus both patches applied.  Every later run then refuses to
    start -- "temporary override target already exists" from the script, and
    `require_clean_worktree` rejecting the patched files.

    Best effort and idempotent: on an already-clean tree every command here is a
    no-op.  The source of truth lives in `rics/non-rt-ric/overrides/` and
    `rics/non-rt-ric/patches/`, never in `it-dep`.
    """
    it_dep = RICS / "non-rt-ric" / "it-dep"
    if not it_dep.is_dir():
        return
    target = it_dep / NON_RT_RIC_OVERRIDE
    if target.exists():
        sh.run(["rm", "-rf", str(target)], note="clearing a stale override copy")
    for patch in NON_RT_RIC_PATCHES:
        path = RICS / "non-rt-ric" / "patches" / patch
        if path.is_file():
            sh.ok([
                "git", "-C", str(it_dep), "apply", "--reverse",
                "--directory=smo-install", str(path),
            ])


def _ric_step(infra: Infra, desired: Mapping[str, Any], paths: Paths, which: str) -> Step:
    # Run from the generated directory, not the repository: `ric-dep/bin/install`
    # writes a generated `ricplt-role.yaml` into its working directory, and the
    # repository is not the place for it.  The scripts resolve their own paths
    # from BASH_SOURCE, so the cwd does not matter to them.
    if which == "near_rt_ric":
        commands = (
            Command(
                argv=("bash", str(RICS / "near-rt-ric" / "install.sh")),
                cwd=paths.generated,
                env={"POLICY_JOB_TIMEOUT": RIC_INSTALL_TIMEOUT},
                note="official ric-dep installer + the A1 policy-type Job",
            ),
        )
        title = "install the near-RT RIC (ric-plt) and A1 policy type 20008"
    else:
        commands = (
            Command(
                argv=("bash", str(RICS / "non-rt-ric" / "scripts" / "pre-install.sh")),
                cwd=paths.generated,
                env={"LOCAL_CHARTMUSEUM_URL": infra.chartmuseum_endpoint},
                note="helm plugins, repos, Strimzi into ChartMuseum, layer-1 charts",
            ),
            Command(
                argv=("bash", str(RICS / "non-rt-ric" / "scripts" / "install.sh")),
                cwd=paths.generated,
                note="ONAP + nonrtric + SMO, already wired to the near-RT RIC's A1 mediator",
            ),
        )
        title = "install the non-RT RIC / SMO (ONAP + nonrtric)"

    def action(sh: Runner, step: Step) -> None:
        if which == "non_rt_ric":
            # Do this first as well as on failure: a run that was killed (Ctrl-C,
            # timeout, pkill) leaves the flavour copied into it-dep and both
            # patches applied, and the installer then refuses to start at all.
            _reset_non_rt_ric_worktree(sh)
        tainted = placement.begin(sh, infra, desired, which)
        try:
            if which == "non_rt_ric":
                _install_non_rt_ric(sh, step)
            else:
                run_commands(sh, step.commands)
            placement.patch_workloads(sh, desired, which)
            if which == "near_rt_ric":
                _reapply_a1_policy_types(sh)
        except BaseException:
            # Leave the it-dep worktree usable, otherwise the retry cannot run.
            if which == "non_rt_ric":
                _reset_non_rt_ric_worktree(sh)
            raise
        finally:
            placement.end(sh, tainted)

    return Step(name=which, title=title, commands=commands, action=action)


def _gpu_step(infra: Infra, paths: Paths) -> Step:
    values = paths.generated / "gpu-operator" / "values.yaml"
    argv = [
        "helm", "upgrade", "--install", "gpu-operator", "nvidia/gpu-operator",
        "-n", "gpu-operator", "--create-namespace",
        "-f", str(values), "--wait", "--timeout", HELM_TIMEOUT,
    ]
    version = infra.components.gpu_operator.version
    if version:
        argv += ["--version", version]

    def action(sh: Runner, step: Step) -> None:
        run_commands(sh, step.commands)
        for instance_node in sorted({n for i in infra.components.vllm for n in i.nodes}):
            _poll(
                sh,
                ["kubectl", "get", "node", instance_node, "-o",
                 "jsonpath={.status.allocatable.nvidia\\.com/gpu}"],
                lambda out: out.strip() not in ("", "0"),
                timeout=900,
                note=f"waiting for the GPU operator to expose nvidia.com/gpu on {instance_node}",
            )

    return Step(
        name="gpu-operator",
        title="install the NVIDIA GPU operator (driver, toolkit, NFD)",
        commands=(
            Command(
                argv=("helm", "repo", "add", "nvidia", "https://helm.ngc.nvidia.com/nvidia",
                      "--force-update")
            ),
            Command(argv=("helm", "repo", "update", "nvidia")),
            Command(argv=tuple(argv)),
        ),
        action=action,
    )


def _vllm_step(infra: Infra, desired: Mapping[str, Any], paths: Paths, instance) -> Step:
    values = paths.generated / "vllm" / instance.name / "values.yaml"
    argv = [
        "helm", "upgrade", "--install", instance.name, str(REPO / "vllm-helm-chart"),
        "-n", instance.namespace, "--create-namespace",
        "-f", str(values), "--wait", "--timeout", VLLM_TIMEOUT,
    ]

    def action(sh: Runner, step: Step) -> None:
        tainted = placement.begin(sh, infra, desired, f"vllm-{instance.name}")
        try:
            sh.run(["kubectl", "create", "namespace", instance.namespace], check=False)
            # The chart's Hugging Face init job reads the token from a Secret
            # unconditionally, so it has to exist even for a public model.
            sh.run_input(
                ["kubectl", "apply", "-f", "-"],
                _hf_secret(instance),
                note=f"Secret {instance.namespace}/hf-token",
            )
            run_commands(sh, step.commands)
            extra = paths.generated / "vllm" / instance.name / "service.yaml"
            if extra.exists():
                sh.run(["kubectl", "apply", "-f", str(extra)], check=False)
        finally:
            placement.end(sh, tainted)

    return Step(
        name=f"vllm-{instance.name}",
        title=f"install vLLM instance {instance.name} (model {instance.model_id})",
        commands=(Command(argv=tuple(argv)),),
        action=action,
    )


def _hf_secret(instance) -> str:
    return (
        "apiVersion: v1\n"
        "kind: Secret\n"
        "metadata:\n"
        "  name: hf-token\n"
        f"  namespace: {instance.namespace}\n"
        "type: Opaque\n"
        "stringData:\n"
        f"  token: {json.dumps(instance.hf_token or '')}\n"
    )


def _verify_step(infra: Infra, desired: Mapping[str, Any]) -> Step:
    def action(sh: Runner, step: Step) -> None:
        if sh.dry_run:
            return
        _report_nodes(sh, infra)
        namespaces: set[str] = set()
        for name, spec in (desired.get("components") or {}).items():
            for namespace in spec["namespaces"]:
                namespaces.add(namespace)
                out = sh.capture(
                    ["kubectl", "-n", namespace, "get", "deploy,sts", "-o", "json"],
                    check=False,
                )
                for item in _json_items(out):
                    ready = item.get("status", {}).get("readyReplicas") or 0
                    wanted = item.get("spec", {}).get("replicas") or 0
                    if ready < wanted:
                        print(
                            f"  [warn] {namespace}/{item['metadata']['name']}: "
                            f"{ready}/{wanted} ready"
                        )

        # Pods are what a human actually looks at, and a workload check alone
        # hides two things that are fine and look broken: a completed init Job's
        # leftover pod, and a pod of a Job that already succeeded.
        total = 0
        outstanding: list[str] = []
        for namespace in sorted(namespaces):
            out = sh.capture(
                ["kubectl", "-n", namespace, "get", "pods", "-o", "json"], check=False
            )
            jobs = {
                item["metadata"]["name"]
                for item in _json_items(
                    sh.capture(
                        ["kubectl", "-n", namespace, "get", "jobs", "-o", "json"],
                        check=False,
                    )
                )
                if any(
                    c.get("type") == "Complete" and c.get("status") == "True"
                    for c in item.get("status", {}).get("conditions", [])
                )
            }
            for pod in _json_items(out):
                total += 1
                phase = pod.get("status", {}).get("phase")
                if phase in ("Running", "Succeeded"):
                    continue
                name = pod["metadata"]["name"]
                notes = []
                for owner in pod["metadata"].get("ownerReferences") or []:
                    if owner.get("kind") == "Job" and owner.get("name") in jobs:
                        notes.append("leftover pod of a Completed Job -- harmless")
                suffix = f"  ({'; '.join(notes)})" if notes else ""
                outstanding.append(f"  {namespace}/{name} {phase}{suffix}")

        if outstanding:
            print(f"\n  {len(outstanding)} of {total} pods not running:")
            for line in outstanding:
                print(line)
        else:
            print(f"\n  all {total} pods running")

    return Step(
        name="verify",
        title="report node and workload readiness",
        action=action,
    )


def _reset_step(infra: Infra, paths: Paths, *, force: bool) -> Step:
    command = Command(
        argv=(
            ssh.ansible_playbook(infra, paths.generated),
            "-i",
            str(paths.inventory),
            "reset.yml",
            "-b",
            "-e",
            "reset_confirmation=yes",
        ),
        cwd=KUBESPRAY,
        note="wipes Kubernetes from every node",
    )
    if not force:
        return Step(
            name="cluster",
            title="(skipped) destroy the cluster",
            commands=(),
            warning="pass --force to run reset.yml; it wipes every node",
        )
    return Step(name="cluster", title="destroy the cluster", commands=(command,))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _helm(*args: str) -> tuple[str, ...]:
    return ("helm", *args)


def _ensure_helm_plugin(sh: Runner, name: str, url: str) -> None:
    if sh.dry_run:
        return
    if name in sh.capture(["helm", "plugin", "list"], check=False):
        return
    sh.run(["helm", "plugin", "install", url], note=f"helm plugin {name}")


def _poll(
    sh: Runner,
    argv: Sequence[str],
    predicate: Callable[[str], bool],
    *,
    timeout: int,
    note: str,
) -> str:
    deadline = time.monotonic() + timeout
    while True:
        out = sh.capture(list(argv), check=False)
        if sh.dry_run or predicate(out):
            return out
        if time.monotonic() > deadline:
            raise StepError(f"timed out after {timeout}s: {note}")
        time.sleep(5)


def _poll_ok(sh: Runner, argv: Sequence[str], *, timeout: int, note: str) -> None:
    """Wait until a command exits 0 (used for HTTP probes)."""
    deadline = time.monotonic() + timeout
    while True:
        if sh.dry_run or sh.ok(list(argv)):
            return
        if time.monotonic() > deadline:
            raise StepError(f"timed out after {timeout}s: {note}")
        time.sleep(5)


def _json_items(raw: str) -> list[Mapping[str, Any]]:
    try:
        return list(json.loads(raw).get("items") or [])
    except (json.JSONDecodeError, AttributeError):
        return []


def _report_nodes(sh: Runner, infra: Infra) -> None:
    out = sh.capture(["kubectl", "get", "nodes", "-o", "wide", "--no-headers"], check=False)
    if out:
        print(out)
    # A taint that outlives its install is invisible in the table above and
    # looks like an unschedulable cluster later, so name it here.
    for node, keys in placement.current_taints(sh, infra).items():
        if placement.TAINT_KEY in keys:
            print(
                f"  [warn] {node} still carries {placement.TAINT_KEY}: "
                "a previous install was interrupted; the next `apply` clears it"
            )
