"""The deployment plan: an ordered list of commands, built but not run.

``plan`` prints it, ``apply`` executes it and ``destroy`` walks the teardown
variant.  Keeping the commands in data (rather than inline in an imperative
script) is what makes ``plan`` trustworthy: it is literally the same list.

Ordering rules that come from the charts, not from taste:

* transport -> cores -> gNBs: a NAD must exist before the pod that references
  it, and a gNB must reach its AMF;
* NADs before the gNB pod: the CNI assigns the interface addresses at pod
  creation and never retries;
* KPM before CCC: CCC consumes the KPM metrics.

Readiness is ``helm --wait`` / ``kubectl rollout status`` only.  The runner does
**not** re-implement the health verdicts -- those belong to the Argo gates
(``ops/scripts``), which run continuously and are the single source of truth.
"""

from __future__ import annotations

import json
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .addressing import AddressPlan
from .config import PtpRole
from .errors import ConfigError, StepError
from .preflight import E2TERM_PORT
from .render import nic, ptp
from .render.gnb import profile as gnb_profile_for
from .sh import Runner

#: Repository root (the parent of the ``runner`` package).
REPO = Path(__file__).resolve().parents[1]

TRANSPORT_DIR = REPO / "tn-mininet-charts"
CORE_DIR = REPO / "core-helm-charts" / "open5gs"
GNB_DIR = REPO / "ran-helm-charts" / "ocudu-gnb"
#: The simulated RAN chart is its own directory under the same repo root, not a
#: sub-chart of the OCUDU one.
RAN_CHARTS_DIR = REPO / "ran-helm-charts"
UERANSIM_CHART = "./ka6g-ueransim"
XAPPS_DIR = REPO / "xapps"
OPS_DIR = REPO / "ops"

#: Fixed release names.  Releases are namespace scoped, so one core per
#: namespace can always be called ``open5gs`` -- which keeps the reference
#: deployment's release names intact.
CORE_RELEASE = "open5gs"
#: Where the vendored gNB charts live, relative to the chart repo root.
GNB_CHART_SUBDIR = "ocudu_helm/charts"
#: The NORI Deployment name, shared with the renderer and the gate script.
NORI_DEPLOY = "nori"
ONOS_RELEASE = "onos"
MININET_RELEASE = "mininet"

GNB_SECRET = "ocudu-netconf-auth"
RICXAPP_NAMESPACE = "ricxapp"

HELM_TIMEOUT = "15m"
ONOS_TIMEOUT = "10m"
#: `kubectl rollout status` for an xApp.  Short on purpose: a pod that cannot
#: pull its image is not going to recover by waiting.
XAPP_ROLLOUT_TIMEOUT = "300s"

#: The ptp4l container inside the PTP pod, named ``<chart>-ptp4l`` by the chart.
#: Named explicitly because the pod has a second container and `kubectl exec`
#: refuses to guess.
PTP4L_CONTAINER = "linuxptp-ptp4l"

#: Asks ptp4l (over its unix socket) what state its port is in, until it says
#: MASTER.  A transmitting node announces itself within a few announce
#: intervals, so 30 s is generous; the point is to fail loudly if the NIC never
#: took the role (an interface without a usable PHC stays LISTENING/FAULTY).
#: ``MASTER`` here is the management data set's own spelling of the state, not
#: our vocabulary for the role.  ``$1`` is the domain -- pmc defaults to 0 and
#: ptp4l ignores a query for another domain, which looks exactly like "no reply".
_TRANSMITTER_QUERY = """
d=$1; shift
query() { pmc -u -b 0 -d "$d" -i "$1" 'GET PORT_DATA_SET' 2>/dev/null; }
check() {
  for iface in "$@"; do
    query "$iface" | grep -Eq 'portState[[:space:]]+MASTER' || return 1
  done
}
i=0
while [ "$i" -lt 30 ]; do
  if check "$@"; then
    for iface in "$@"; do query "$iface"; done
    exit 0
  fi
  i=$((i + 1)); sleep 1
done
echo "ptp4l did not reach MASTER on $* within 30s; port state follows:" >&2
for iface in "$@"; do query "$iface" >&2 || true; done
exit 1
"""


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    note: str = ""
    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    ignore_failure: bool = False
    #: True when an argument holds a freshly generated credential: it is real
    #: when executed but redacted when printed.
    secret: bool = False

    def printable_argv(self) -> tuple[str, ...]:
        if not self.secret:
            return self.argv
        return tuple(
            "password=<random>" if arg.startswith("--from-literal=password=") else arg
            for arg in self.argv
        )


@dataclass(frozen=True)
class Step:
    name: str
    title: str
    commands: tuple[Command, ...]
    warning: str | None = None

    def __str__(self) -> str:
        return self.title


@dataclass(frozen=True)
class DeployPlan:
    steps: tuple[Step, ...]
    warnings: tuple[str, ...] = ()

    def step_names(self) -> list[str]:
        return [s.name for s in self.steps]


def outdir_default() -> Path:
    return REPO / "runner" / "generated"


def build_deploy(
    plan: AddressPlan,
    outdir: Path,
    *,
    e2term_addr: str | None = None,
    e2term_port: str = E2TERM_PORT,
    descriptors: dict[str, Any] | None = None,
) -> DeployPlan:
    testbed = plan.testbed
    steps: list[Step] = []
    warnings: list[str] = []

    if (
        testbed.argo_enabled
        or testbed.nori.enabled
        or testbed.xapps
        or tuple(nic.targets(plan))
    ):
        steps.append(_images_step(plan))

    if plan.uses_transport:
        steps.append(_transport_step(plan, outdir))
    elif testbed.transport.enabled:
        warnings.append(
            "transport.enabled is true but no core is using it; the transport "
            "step was not created"
        )

    # One core release per CORE, not per radio: two gNBs may point at one core.
    for core_plan in plan.cores:
        if core_plan.gnb_count == 0:
            continue  # unused core: nothing to deploy (config validation warns)
        steps.append(_core_step(core_plan, outdir))
    # Simulated gNBs come next: they need the core and the fabric, but none of
    # the host hardware the OCUDU radios need, so nothing has to happen first.
    steps.extend(_ueransim_steps(plan, outdir))
    # Before the radios: the VF MAC/VLAN must exist before the gNB binds the VF.
    steps.extend(_nic_steps(plan, outdir))
    # Then the clock: an unlocked PHC gives a cell that comes up and carries
    # nothing, which looks like a fronthaul fault.
    steps.extend(_ptp_steps(plan, outdir))
    for pair in plan.pairs:
        if pair.pair.gnb.simulated:
            continue  # deployed by its UERANSIM release, not as a gNB release
        steps.append(
            _gnb_step(pair, outdir, e2term_addr=e2term_addr, e2term_port=e2term_port)
        )
    if testbed.nori.enabled:
        steps.append(
            _nori_step(
                plan, outdir, e2term_addr=e2term_addr, e2term_port=e2term_port
            )
        )
    if testbed.xapps:
        steps.append(_xapps_step(plan, outdir, descriptors=descriptors))
    if testbed.argo_enabled:
        steps.append(_argo_step(testbed.argo_cron, testbed.argo_schedule, outdir))

    return DeployPlan(steps=tuple(steps), warnings=tuple(warnings))


def _images_step(plan: AddressPlan) -> Step:
    config_path = (plan.testbed.source or Path("testbed.yaml")).expanduser().resolve()
    return Step(
        name="images",
        title="scenario images: build and push missing registry images",
        commands=(
            Command(
                argv=(
                    sys.executable,
                    "-m",
                    "runner",
                    "--config",
                    str(config_path),
                    "images",
                ),
                cwd=REPO,
                note="only images whose tags are absent from the registry are built and pushed",
            ),
        ),
    )


def build_destroy(plan: AddressPlan) -> DeployPlan:
    """Teardown, in reverse order.  Namespaces are kept (PVCs hold data)."""
    testbed = plan.testbed
    steps: list[Step] = []

    if testbed.argo_enabled:
        steps.append(
            Step(
                name="argo",
                title="Argo: remove the ka6g objects (engine kept)",
                commands=(
                    Command(
                        argv=("./argo/install.sh",),
                        cwd=OPS_DIR,
                        env={"UNINSTALL": "true"},
                        note="removes the WorkflowTemplate, CronWorkflow and RBAC",
                    ),
                ),
            )
        )

    if testbed.xapps:
        # dms_cli takes the *xApp* name from the descriptor ("hw-python"), not
        # the id used in testbed.yaml ("kpm"). Using the id silently uninstalls
        # nothing and leaves the old pod running.
        from .render import xapps as xapps_render

        names = {
            key: entry["name"] for key, entry in xapps_render.render(plan).items()
        }
        for name in reversed(testbed.xapps):
            steps.append(
                Step(
                    name=f"xapp-{name}",
                    title=f"xApp {name}: uninstall ({names[name]})",
                    commands=(
                        Command(
                            argv=("dms_cli", "uninstall", names[name], RICXAPP_NAMESPACE),
                            ignore_failure=True,
                        ),
                    ),
                )
            )

    # NORI joins the radio namespace, so it is removed before the gNB release
    # that may own that namespace's move (teardown runs in reverse order).
    if testbed.nori.enabled:
        steps.append(
            Step(
                name="nori",
                title=f"NORI: delete the ns-3 simulator in {testbed.nori.namespace}",
                commands=(
                    Command(
                        argv=(
                            "kubectl",
                            "-n",
                            testbed.nori.namespace,
                            "delete",
                            "deployment",
                            NORI_DEPLOY,
                            "--ignore-not-found",
                        ),
                    ),
                ),
            )
        )

    for pair in reversed(plan.pairs):
        if pair.pair.gnb.simulated:
            continue
        gnb_ns = pair.pair.gnb.namespace
        gnb_profile = gnb_profile_for(pair.pair.gnb.kind)
        steps.append(
            Step(
                name=f"gnb-{pair.pair.gnb.id}",
                title=f"gNB {pair.pair.gnb.id}: uninstall + delete NADs",
                commands=(
                    Command(
                        argv=("helm", "uninstall", gnb_profile.release, "-n", gnb_ns),
                        ignore_failure=True,
                    ),
                    # Deleted by name rather than from the rendered file, so a
                    # teardown cannot depend on a previous `render`.
                    Command(
                        argv=(
                            "kubectl",
                            "-n",
                            gnb_ns,
                            "delete",
                            "network-attachment-definitions",
                            gnb_profile.nad_n2,
                            gnb_profile.nad_n3,
                            "--ignore-not-found",
                        ),
                        ignore_failure=True,
                        note="NAD cleanup: a stale NAD makes a later pod attach to an old IP",
                    ),
                ),
            )
        )

    # PTP goes with the radio it synchronises: removed after the gNB, before the
    # NIC prep that the gNB needed first.
    for target in reversed(list(ptp.targets(plan))):
        steps.append(
            Step(
                name=target.name,
                title=f"PTP {target.interface_list} on {target.node}: uninstall",
                commands=(
                    Command(
                        argv=(
                            "helm",
                            "uninstall",
                            target.name,
                            "-n",
                            ptp.PTP_NAMESPACE,
                        ),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    # The NIC DaemonSets go last among the RAN objects: they are what the gNB
    # needed to start, and nothing else depends on them.
    for target in nic.targets(plan):
        steps.append(
            Step(
                name=f"nic-{target.node}-{nic.slug(target.pf)}",
                title=f"NIC {target.pf} on {target.node}: remove the DaemonSet",
                commands=(
                    Command(
                        argv=(
                            "kubectl",
                            "-n",
                            target.namespace,
                            "delete",
                            "daemonset,configmap",
                            target.name,
                            "--ignore-not-found",
                        ),
                        ignore_failure=True,
                        note="the NIC keeps its current settings: no attempt is made to undo them",
                    ),
                ),
            )
        )

    # The simulated fleet goes after the radios it shares a namespace with, and
    # before the cores it talks to.
    for release in reversed(_ueransim_releases(plan)):
        steps.append(
            Step(
                name=release.name,
                title=(
                    f"simulated gNBs of core {release.core_id}: uninstall "
                    f"({release.name} in {release.namespace})"
                ),
                commands=(
                    Command(
                        argv=(
                            "helm",
                            "uninstall",
                            release.name,
                            "-n",
                            release.namespace,
                        ),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    # One uninstall per CORE, not per radio: several gNBs (and a whole simulated
    # fleet) may point at one core, and its release is deployed once.
    for core_plan in reversed(plan.cores):
        if core_plan.gnb_count == 0:
            continue
        core = core_plan.core
        steps.append(
            Step(
                name=f"core-{core.id}",
                title=f"core {core.id}: uninstall (NADs and PVC removed with the release)",
                commands=(
                    Command(
                        argv=("helm", "uninstall", CORE_RELEASE, "-n", core.namespace),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    if plan.uses_transport:
        ns = testbed.transport.namespace
        steps.append(
            Step(
                name="transport",
                title="transport: uninstall Mininet then ONOS",
                commands=(
                    Command(
                        argv=("helm", "uninstall", MININET_RELEASE, "-n", ns),
                        ignore_failure=True,
                    ),
                    Command(
                        argv=("helm", "uninstall", ONOS_RELEASE, "-n", ns),
                        ignore_failure=True,
                    ),
                ),
            )
        )

    return DeployPlan(steps=tuple(steps))


# --------------------------------------------------------------------------- //
# steps
# --------------------------------------------------------------------------- //


def _transport_step(plan: AddressPlan, outdir: Path) -> Step:
    ns = plan.testbed.transport.namespace
    return Step(
        name="transport",
        title="transport network: ONOS then Mininet",
        warning=(
            "all gNB/core pairs share this one Mininet pod. Re-rendering the "
            "topology restarts it and interrupts the data path of EVERY pair."
        ),
        commands=(
            Command(
                argv=(
                    "helm",
                    "upgrade",
                    "--install",
                    ONOS_RELEASE,
                    "./onos",
                    "-n",
                    ns,
                    "--create-namespace",
                    "--wait",
                    "--timeout",
                    ONOS_TIMEOUT,
                ),
                cwd=TRANSPORT_DIR,
            ),
            Command(
                argv=("kubectl", "-n", ns, "rollout", "status", "deployment/onos-onos"),
            ),
            Command(
                argv=(
                    "helm",
                    "upgrade",
                    "--install",
                    MININET_RELEASE,
                    "./mininet",
                    "-n",
                    ns,
                    "-f",
                    str(outdir / "mininet" / "values.yaml"),
                    # The chart reads files/topology.json by default; the
                    # generated topology is supplied as a value so the chart
                    # itself stays generic.
                    "--set-file",
                    f"topology={outdir / 'mininet' / 'topology.json'}",
                    "--wait",
                    "--timeout",
                    HELM_TIMEOUT,
                ),
                cwd=TRANSPORT_DIR,
                note="values carry the topology-derived interface list",
            ),
            Command(
                argv=("kubectl", "-n", ns, "rollout", "status", "deployment/mininet"),
            ),
        ),
    )


def _core_step(core_plan, outdir: Path) -> Step:
    core = core_plan.core
    values = outdir / "core" / core.id / "values.yaml"
    return Step(
        name=f"core-{core.id}",
        title=f"core {core.id}: Open5GS in {core.namespace}",
        commands=(
            Command(
                argv=(
                    "helm",
                    "upgrade",
                    "--install",
                    CORE_RELEASE,
                    "./open5gs",
                    "-n",
                    core.namespace,
                    "--create-namespace",
                    "--post-renderer",
                    "./post-render.sh",
                    "-f",
                    str(values),
                    "--wait",
                    "--wait-for-jobs",
                    "--timeout",
                    HELM_TIMEOUT,
                ),
                cwd=CORE_DIR,
                note="--wait-for-jobs covers the subscriber provisioning Job",
            ),
            Command(
                argv=(
                    "kubectl",
                    "-n",
                    core.namespace,
                    "rollout",
                    "status",
                    "deployment/open5gs-amf",
                ),
            ),
        ),
    )


def _ueransim_releases(plan: AddressPlan):
    """The simulated fleets, grouped into releases (see render.ueransim)."""
    from .render import ueransim as ueransim_render

    return ueransim_render.releases(plan)


def _ueransim_steps(plan: AddressPlan, outdir: Path) -> list[Step]:
    """One step per simulated fleet: ``kind: ueransim`` entries in ``gnbs[]``.

    The chart creates its own N2/N3 NADs, its gNB StatefulSets and the UE
    StatefulSets from the rendered values, so the step is a single Helm upgrade
    plus one explicit wait per gNB.  The wait is per gNB on purpose: a fleet
    that came up with one member missing should name that member, not report
    "release not ready".
    """
    steps: list[Step] = []
    for release in _ueransim_releases(plan):
        values = outdir / release.values_path
        commands: list[Command] = [
            Command(
                argv=(
                    "helm",
                    "upgrade",
                    "--install",
                    release.name,
                    UERANSIM_CHART,
                    "-n",
                    release.namespace,
                    "--create-namespace",
                    "-f",
                    str(values),
                    "--wait",
                    "--timeout",
                    HELM_TIMEOUT,
                ),
                cwd=RAN_CHARTS_DIR,
                note=(
                    "values carry the derived N2/N3 addresses, the IMSI block "
                    "and the switch each gNB is attached to"
                ),
            )
        ]
        for pair in release.pairs:
            commands.append(
                Command(
                    argv=(
                        "kubectl",
                        "-n",
                        release.namespace,
                        "rollout",
                        "status",
                        f"statefulset/{release.name}-gnb-{pair.pair.gnb.id}",
                        "--timeout=300s",
                    ),
                )
            )
        steps.append(
            Step(
                name=release.name,
                title=(
                    f"simulated gNBs for core {release.core_id}: "
                    f"{len(release.pairs)} x ueransim in {release.namespace}"
                ),
                commands=tuple(commands),
            )
        )
    return steps


def _nic_steps(plan: AddressPlan, outdir: Path) -> list[Step]:
    """One step per (node, PF) whose NIC needs host-side preparation.

    `rollout status` is the point of this step: the DaemonSet's readiness probe
    only passes once the marker file says the NIC reached the requested state,
    so a VF that never came back (operator policy not applied, wrong PF name)
    fails here — before the gNB starts and fails with a vfio error nobody can
    trace back to the NIC.
    """
    steps: list[Step] = []
    for target in nic.targets(plan):
        steps.append(
            Step(
                name=f"nic-{target.node}-{nic.slug(target.pf)}",
                title=(
                    f"NIC {target.pf} on {target.node}: ring buffers, "
                    f"{len(target.nic.vfs)} VF(s) -> {target.namespace}"
                ),
                commands=(
                    Command(
                        argv=(
                            "kubectl",
                            "apply",
                            "-f",
                            str(outdir / target.artifact),
                        ),
                    ),
                    Command(
                        argv=(
                            "kubectl",
                            "-n",
                            target.namespace,
                            "rollout",
                            "status",
                            f"daemonset/{target.name}",
                            "--timeout=300s",
                        ),
                        note="waits for the readiness marker: the NIC actually reached the state",
                    ),
                ),
            )
        )
    return steps


def _ptp_steps(plan: AddressPlan, outdir: Path) -> list[Step]:
    """One step per node that declares a ``ptp`` block.

    `rollout status` is the point of the step, exactly as for the NIC prep: the
    chart's readiness probe withdraws when offsetFromMaster exceeds the
    configured limit, so a node whose PTP never locks fails here — before the
    gNB starts and produces a cell on a free-running clock.

    A transmitter has no offsetFromMaster to watch -- the chart's probes only
    measure the receiving side -- so for that role the step asserts the thing
    that actually matters instead: the port reached MASTER state, i.e. this node
    is really the clock source the RU will lock to.
    """
    steps: list[Step] = []
    for target in ptp.targets(plan):
        settings = target.settings
        transmits = settings.role is PtpRole.TRANSMITTER
        if transmits:
            role_label = f", transmitter (clockClass {settings.clock_class})"
            readiness = "readiness = port reached MASTER state"
        else:
            role_label = ""
            readiness = "readiness = offsetFromMaster within the limit"
        commands = [
            Command(
                argv=(
                    "helm",
                    "upgrade",
                    "--install",
                    target.name,
                    f"./{GNB_CHART_SUBDIR}/linuxptp",
                    "-n",
                    ptp.PTP_NAMESPACE,
                    "--create-namespace",
                    # The site layer we already maintained by hand, then
                    # the generated per-node layer on top of it.
                    "-f",
                    "../linuxptp/values.yaml",
                    "-f",
                    str(outdir / target.artifact),
                    "--wait",
                    "--timeout",
                    HELM_TIMEOUT,
                ),
                cwd=GNB_DIR,
                note="chart is vendored with the gNB chart",
            ),
            Command(
                argv=(
                    "kubectl",
                    "-n",
                    ptp.PTP_NAMESPACE,
                    "rollout",
                    "status",
                    f"daemonset/{target.name}",
                    "--timeout=300s",
                ),
                note=readiness,
            ),
        ]
        if transmits:
            commands.append(
                Command(
                    argv=(
                        "kubectl",
                        "-n",
                        ptp.PTP_NAMESPACE,
                        "exec",
                        f"daemonset/{target.name}",
                        "-c",
                        PTP4L_CONTAINER,
                        "--",
                        "sh",
                        "-c",
                        _TRANSMITTER_QUERY,
                        "sh",
                        str(settings.domain),
                        *target.interfaces,
                    ),
                    note="pmc: every PTP interface reports portState MASTER",
                )
            )
        steps.append(
            Step(
                name=target.name,
                title=(
                    f"PTP on {target.node}: {target.interface_list} "
                    f"(domain {settings.domain}, {settings.transport}"
                    f"{role_label}) -> {ptp.PTP_NAMESPACE}"
                ),
                commands=tuple(commands),
            )
        )
    return steps


def _gnb_step(
    pair, outdir: Path, *, e2term_addr: str | None, e2term_port: str = E2TERM_PORT
) -> Step:
    gnb = pair.pair.gnb
    values = outdir / "gnb" / gnb.id / "values.yaml"
    nads = outdir / "gnb" / gnb.id / "nads.yaml"
    # Chart, release and deployment names follow the implementation, not a
    # constant: `kind` in the config selects them (see render/gnb.PROFILES).
    gnb_profile = gnb_profile_for(gnb.kind)

    env: dict[str, str] = {}
    if e2term_addr:
        env["OCUDU_O1_E2_ADDR"] = e2term_addr
        # The post-renderer injects the E2 block; the port is the RIC Service's
        # SCTP port, which a reinstall can move.
        env["OCUDU_O1_E2_PORT"] = e2term_port

    return Step(
        name=f"gnb-{gnb.id}",
        title=(
            f"gNB {gnb.id}: NADs + {gnb.kind.value} ({gnb.split.value}) in "
            f"{gnb.namespace} (core {pair.pair.core.id})"
        ),
        commands=(
            Command(
                argv=("kubectl", "apply", "-f", str(nads)),
                note="NADs must exist before the pod: the CNI never retries",
            ),
            Command(
                argv=(
                    "kubectl",
                    "-n",
                    gnb.namespace,
                    "create",
                    "secret",
                    "generic",
                    GNB_SECRET,
                    f"--from-literal=password={secrets.token_urlsafe(32)}",
                ),
                ignore_failure=True,
                secret=True,
                note="ignored when the Secret already exists (it is never rotated)",
            ),
            Command(
                argv=(
                    "helm",
                    "upgrade",
                    "--install",
                    gnb_profile.release,
                    f"./{GNB_CHART_SUBDIR}/{gnb_profile.chart}",
                    "-n",
                    gnb.namespace,
                    # The chart's own defaults are NOT the reference deployment:
                    # O1, the radio parameters and the CPU map live in this
                    # sibling values file.  It must be the base layer, with the
                    # generated per-site values on top of it.
                    "-f",
                    "values.yaml",
                    "-f",
                    str(values),
                    "--post-renderer",
                    "./post-render.py",
                ),
                cwd=GNB_DIR,
                env=env,
                note="the post-renderer injects the E2 block and the O1 call-home",
            ),
            Command(
                argv=(
                    "kubectl",
                    "-n",
                    gnb.namespace,
                    "rollout",
                    "status",
                    "deployment/ocudu-gnb",
                ),
            ),
        ),
    )


def _xapps_step(
    plan: AddressPlan, outdir: Path, *, descriptors: dict[str, Any] | None = None
) -> Step:
    commands: list[Command] = []
    if descriptors is None:
        descriptors = json.loads(
            (outdir / "xapps" / "descriptors.json").read_text(encoding="utf-8")
        )
    payload = descriptors
    for name in plan.testbed.xapps:
        entry = payload[name]
        xapp_dir = XAPPS_DIR / {
            "kpm": "kpm-python-xapp",
            "ccc": "ccc-python-x-app",
        }[name]
        generated = outdir / "xapps" / f"{name}-config-file.json"
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_text(json.dumps(entry["document"], indent=2) + "\n", encoding="utf-8")

        commands += [
            Command(
                argv=(
                    "dms_cli",
                    "onboard",
                    str(generated),
                    "init/schema.json",
                ),
                cwd=xapp_dir,
                note=f"{name}: onboard the descriptor (registry + InfluxDB patched)",
            ),
            Command(
                argv=("dms_cli", "uninstall", entry["name"], RICXAPP_NAMESPACE),
                cwd=xapp_dir,
                ignore_failure=True,
            ),
            Command(
                argv=(
                    "dms_cli",
                    "install",
                    entry["name"],
                    entry["version"],
                    RICXAPP_NAMESPACE,
                    "--overridefile",
                    "override-values.yaml",
                ),
                cwd=xapp_dir,
                note=f"image {entry['image']} must already be in the registry",
            ),
            Command(
                argv=(
                    "kubectl",
                    "-n",
                    RICXAPP_NAMESPACE,
                    "rollout",
                    "status",
                    f"deployment/ricxapp-{entry['name']}",
                    # Bounded like every other wait: an image the nodes cannot
                    # pull (e.g. a registry they only reach over plain HTTP)
                    # must fail the step, not hang the whole apply forever.
                    f"--timeout={XAPP_ROLLOUT_TIMEOUT}",
                ),
            ),
        ]
    return Step(
        name="xapps",
        title=f"xApps: {', '.join(plan.testbed.xapps)} in {RICXAPP_NAMESPACE}",
        commands=tuple(commands),
    )


def _nori_step(
    plan: AddressPlan,
    outdir: Path,
    *,
    e2term_addr: str | None,
    e2term_port: str = E2TERM_PORT,
) -> Step:
    """Apply the generated NORI Deployment.

    Unlike the charts there is no `helm --wait` to lean on: the manifest is a
    plain object, so the step applies it and then waits for the rollout.  Readiness
    here means the container started, not that ns-3 finished coming up -- the
    simulator takes minutes before it speaks E2, which is the gate's job to
    confirm, not the deploy step's.
    """
    nori = plan.testbed.nori
    manifest = outdir / "nori" / "deployment.yaml"
    commands = [
        Command(
            argv=("kubectl", "apply", "-f", str(manifest)),
            note=(
                f"E2 terminator {e2term_addr}:{e2term_port}"
                if e2term_addr
                else "E2 target UNRESOLVED — rendered with --enableE2=False"
            ),
        ),
        Command(
            argv=(
                "kubectl",
                "-n",
                nori.namespace,
                "rollout",
                "status",
                f"deployment/{NORI_DEPLOY}",
                "--timeout=300s",
            ),
        ),
    ]
    return Step(
        name="nori",
        title=f"NORI: ns-3 simulator in {nori.namespace} on {nori.node}",
        commands=tuple(commands),
        warning=(
            None
            if e2term_addr
            else "the RIC E2 terminator could not be resolved; NORI is rendered "
            "with E2 disabled and will not appear in the RIC"
        ),
    )


def _argo_step(cron: bool, schedule: str, outdir: Path) -> Step:
    commands = [
        Command(
            argv=("./argo/install.sh",),
            cwd=OPS_DIR,
            env={"INSTALL_CRON": "true" if cron else "false"},
        )
    ]
    # The gates run as ka6g-ops inside the cluster, so every namespace they read
    # needs a Role.  ops/argo/rbac.yaml only knows the reference namespaces; the
    # runner generates the rest from the testbed description.
    generated_rbac = outdir / "argo" / "rbac.generated.yaml"
    if generated_rbac.exists() and generated_rbac.stat().st_size > 0:
        commands.append(
            Command(
                argv=("kubectl", "apply", "-f", str(generated_rbac)),
                note="Roles/RoleBindings for namespaces beyond the reference set",
            )
        )
    # install.sh applied the reference template; this one carries the real
    # gNB/core stack list rendered from testbed.yaml.
    rendered_template = outdir / "argo" / "workflowtemplate-ops.yaml"
    if rendered_template.exists():
        commands.append(
            Command(
                argv=("kubectl", "apply", "-f", str(rendered_template)),
                note="WorkflowTemplate with the stacks rendered from the config",
            )
        )
    # And the CronWorkflow with the cadence from `argo.schedule`.  install.sh
    # already applied the reference one (schedules: */10) when cron is on, so
    # this apply runs AFTER it on purpose: ours is the one that survives.
    if cron:
        rendered_cron = outdir / "argo" / "cronworkflow-reconcile.yaml"
        if rendered_cron.exists():
            commands.append(
                Command(
                    argv=(
                        "kubectl",
                        "apply",
                        "--dry-run=server",
                        "-f",
                        str(rendered_cron),
                    ),
                    note="validate the CronWorkflow against the installed CRDs",
                )
            )
            commands.append(
                Command(
                    argv=("kubectl", "apply", "-f", str(rendered_cron)),
                    note=f"CronWorkflow: reconcile every '{schedule}'",
                )
            )
    return Step(
        name="argo",
        title=(
            f"Argo: install/upgrade the ops loop "
            f"(cron={'on, ' + schedule if cron else 'off'})"
        ),
        commands=tuple(commands),
    )


# --------------------------------------------------------------------------- //
# execution
# --------------------------------------------------------------------------- //


def execute(
    deploy: DeployPlan,
    sh: Runner,
    *,
    only: list[str] | None = None,
    confirm: bool = False,
) -> None:
    selected = _select(deploy, only)

    for step in selected:
        if step.warning:
            print(f"  WARNING: {step.warning}")
    if confirm and not sh.dry_run:
        names = ", ".join(s.name for s in selected)
        answer = input(f"\nAbout to execute: {names}\nContinue? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            raise StepError("aborted by the user")

    for step in selected:
        print(f"\n=== {step.name}: {step.title} ===")
        if step.warning:
            print(f"  WARNING: {step.warning}")
        for command in step.commands:
            try:
                sh.run(
                    command.argv,
                    note=command.note or None,
                    check=not command.ignore_failure,
                    env=command.env or None,
                    cwd=command.cwd,
                )
            except StepError as exc:
                raise StepError(f"[{step.name}] {exc}") from exc


def _select(deploy: DeployPlan, only: list[str] | None) -> list[Step]:
    if not only:
        return list(deploy.steps)
    known = deploy.step_names()
    unknown = [name for name in only if name not in known]
    if unknown:
        raise ConfigError(
            f"--only: unknown step(s) {', '.join(unknown)}. "
            f"Available: {', '.join(known)}"
        )
    return [step for step in deploy.steps if step.name in only]
