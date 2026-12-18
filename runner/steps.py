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
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .addressing import AddressPlan
from .config import PtpRole
from .errors import ConfigError, RenderError, StepError
from . import discover
from . import o1 as o1_mod
from .preflight import E2TERM_PORT
from .render import nic, ptp
from .render import rapps as rapps_render
from .render import split as split_render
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

#: The rApp deploy races the ACM's asynchronous prime: the rAppManager creates
#: the composition instance while the definition is still PRIMING, which the ACM
#: answers with 400 (~1 s early, measured).  ``rappctl`` resumes from its state
#: file, so re-running it retries the deploy alone; two extra attempts over a
#: minute cover the prime with a wide margin.
RAPP_INSTALL_RETRIES = 2
RAPP_INSTALL_RETRY_DELAY = 20.0

#: Waits for the rApp's Deployment to exist and become available.  `$1` is the
#: namespace, `$2` the release name.  It cannot be a bare `kubectl rollout
#: status`: the Helm release is created by the ACM a moment after the
#: rAppManager returns, so the object may not exist yet and `rollout status`
#: fails instantly on NotFound.  `rappctl install --wait` is not a substitute:
#: it greps for a `status` field while the API answers `state` (verified live),
#: so it times out even when the rApp deployed.
_RAPP_READY_QUERY = """
ns=$1; name=$2
i=0
while [ "$i" -lt 36 ]; do
  if kubectl -n "$ns" get deployment "$name" >/dev/null 2>&1; then
    kubectl -n "$ns" rollout status "deployment/$name" --timeout=120s && exit 0
    break
  fi
  i=$((i + 1)); sleep 5
done
echo "rApp Deployment $ns/$name did not become ready; the ACM may have refused the chart:" >&2
kubectl -n "$ns" get deployment,pods >&2 || true
exit 1
"""

#: Makes the rApp absent, whatever state a previous run left it in.  `$1` base
#: URL, `$2` rApp id, `$3` instance id (may be empty).
#:
#: `rappctl uninstall` alone is not enough: it aborts the whole chain when the
#: UNDEPLOY call fails, and UNDEPLOY fails on an instance left UNDEPLOYED by a
#: failed deploy -- so the package (and the ACM instance behind it, which holds
#: its element UUID) is never deleted and every later install is rejected.  This
#: guard deletes the instance, deprimes and deletes the package, then VERIFIES.
_RAPP_ABSENT_QUERY = """
base=$1; rapp=$2; iid=$3
code=$(curl -s -o /dev/null -w '%{http_code}' "$base/rapps/$rapp" || true)
if [ "$code" = "404" ] || [ "$code" = "000" ]; then
  echo "$rapp: not present"
  exit 0
fi
[ -n "$iid" ] && curl -s -o /dev/null -X DELETE "$base/rapps/$rapp/instance/$iid" || true
curl -s -o /dev/null -X PUT -H 'Content-Type: application/json' \
  --data '{"primeOrder":"DEPRIME"}' "$base/rapps/$rapp" || true
curl -s -o /dev/null -X DELETE "$base/rapps/$rapp" || true
final=$(curl -s -o /dev/null -w '%{http_code}' "$base/rapps/$rapp" || true)
if [ "$final" = "404" ]; then
  echo "$rapp: removed"
  exit 0
fi
echo "could not remove rApp $rapp (HTTP $final); remove its instance in the rAppManager or ACM first" >&2
exit 1
"""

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
    #: How many times to re-run this command after a failure, and how long to
    #: wait between attempts.  Only for commands that RESUME rather than restart
    #: (``rappctl`` continues from its state file), because a retry of anything
    #: else could duplicate the work it already did.
    retries: int = 0
    retry_delay: float = 20.0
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
    rapps_manifest: dict[str, Any] | None = None,
    rappmanager_url: str | None = None,
) -> DeployPlan:
    testbed = plan.testbed
    steps: list[Step] = []
    warnings: list[str] = []
    # The gNB dials the SMO.  The address is a constant of the install (see
    # `o1.CALL_HOME`), passed explicitly so the chart's own default cannot drift
    # from it -- and there is no switch to leave it out: every OCUDU function is
    # an O1 managed element.
    call_home = o1_mod.CALL_HOME

    if (
        testbed.argo_enabled
        or testbed.nori.enabled
        or testbed.xapps
        or testbed.rapps
        or tuple(nic.targets(plan))
        or any(gnb.ocudu is not None and not gnb.simulated for gnb in testbed.gnbs)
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
    # Before the radios: the O1 charts mount a per-function host-key Secret that
    # `o1 register` also installs in the SMO, and a pod cannot start until the
    # Secret exists. Creating it here keeps the identity stable across replays.
    if o1_mod.devices(plan):
        steps.append(_o1_hostkeys_step(plan))
    for pair in plan.pairs:
        if pair.pair.gnb.simulated:
            continue  # deployed by its UERANSIM release, not as a gNB release
        if pair.pair.gnb.is_split:
            steps.append(
                _split_gnb_step(
                    pair,
                    outdir,
                    e2term_addr=e2term_addr,
                    e2term_port=e2term_port,
                    call_home=call_home,
                )
            )
            continue
        steps.append(
            _gnb_step(
                pair,
                outdir,
                e2term_addr=e2term_addr,
                e2term_port=e2term_port,
                call_home=call_home,
            )
        )
    # O1 registration comes after the radios (they must present the host key the
    # SMO was told about). The HOST-KEY Secret itself is created earlier, by its
    # own step: the chart mounts it, so the pod does not start without it.
    # A plan with no OCUDU radio has nothing to register, so the step is not
    # created at all -- and on a cluster without the SMO it skips itself with a
    # warning (`runner o1 register` resolves the endpoint at run time).
    if o1_mod.devices(plan):
        steps.append(_o1_step(plan))
    if testbed.nori.enabled:
        steps.append(
            _nori_step(
                plan, outdir, e2term_addr=e2term_addr, e2term_port=e2term_port
            )
        )
    if testbed.xapps:
        steps.append(_xapps_step(plan, outdir, descriptors=descriptors))
    # rApps come after the xApps: an rApp publishes A1 policies for a consumer
    # to enforce, and the consumer is the CCC xApp.  The rAppManager that
    # deploys them belongs to the Non-Rt RIC install (`infra`), so it is a
    # precondition of this step, not something the runner brings up.
    if testbed.rapps:
        steps.append(
            _rapps_step(
                plan, outdir, rapps=rapps_manifest, base_url=rappmanager_url
            )
        )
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


def _o1_hostkeys_step(plan: AddressPlan) -> Step:
    """Create the per-function NETCONF host-key Secrets.

    The O1 charts mount `<release>-netconf-hostkey` into both the netconf-server
    (as its SSH identity) and the O1 adapter (whose `known_hosts` entry pins it),
    so the Secret has to exist before the pod starts. `o1 register` later reuses
    the same keys for the SMO allow-list; it never rotates them.
    """
    config_path = (plan.testbed.source or Path("testbed.yaml")).expanduser().resolve()
    return Step(
        name="o1-hostkeys",
        title="O1: per-function NETCONF host keys (Secret, never rotated)",
        commands=(
            Command(
                argv=(
                    sys.executable,
                    "-m",
                    "runner",
                    "--config",
                    str(config_path),
                    "o1",
                    "hostkeys",
                ),
                cwd=REPO,
                note="reused when it already exists, so the SMO registration survives",
            ),
        ),
    )


def build_destroy(
    plan: AddressPlan,
    outdir: Path | None = None,
    *,
    rappmanager_url: str | None = None,
) -> DeployPlan:
    """Teardown, in reverse order.  Namespaces are kept (PVCs hold data)."""
    testbed = plan.testbed
    steps: list[Step] = []
    # Only the rApp teardown needs generated files: the lifecycle tool lives in
    # the staged tree, and the instance id it recorded is what lets the removal
    # undeploy before deleting the package.
    outdir = outdir or outdir_default()

    if testbed.argo_enabled:
        steps.append(_argo_teardown_step())

    if testbed.rapps:
        # Reverse of the deploy order: the rApp goes before the xApp that
        # consumes its policies, so nothing is left publishing A1 policies into
        # a near-RT RIC that is already being torn down behind it.
        entries = rapps_render.render(plan)
        for name in reversed(testbed.rapps):
            entry = entries[name]
            stage = rapps_render.stage(entry, outdir)
            instance_id = rapps_render.state_value(entry, outdir, "instance_id")
            argv = [
                "bash",
                str(stage / "rappctl"),
                "uninstall",
                "--rapp-id",
                entry["rapp_id"],
                "--app-dir",
                str(stage / entry["package"]),
            ]
            if instance_id:
                argv += ["--instance-id", instance_id]
            if rappmanager_url:
                argv += ["--base-url", rappmanager_url]
            teardown = [
                Command(
                    argv=tuple(argv),
                    cwd=stage,
                    env={"RAPP_MANAGER_HOST": testbed.cluster.access_ip},
                    ignore_failure=True,
                )
            ]
            if rappmanager_url:
                # `rappctl uninstall` aborts at UNDEPLOY when the previous deploy
                # failed half-way, leaving the package (and its ACM instance)
                # behind; the guard removes it and verifies.
                teardown.append(
                    Command(
                        argv=(
                            "bash",
                            "-c",
                            _RAPP_ABSENT_QUERY,
                            "rapp-absent",
                            rappmanager_url,
                            entry["rapp_id"],
                            instance_id or "",
                        ),
                        ignore_failure=True,
                        note="fall back to deleting it through the API when "
                        "undeploy refuses a half-failed deploy",
                    )
                )
            steps.append(
                Step(
                    name=f"rapp-{name}",
                    title=(
                        f"rApp {name}: undeploy, delete the instance and the "
                        f"package ({entry['rapp_id']})"
                    ),
                    commands=tuple(teardown),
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

    # Remove this scenario's O1 authorisations before the radios go away: after
    # the uninstall there is nothing left to identify them by, and a leftover
    # entry would authorise a device that no longer exists.
    if o1_mod.devices(plan):
        config_path = (
            testbed.source or Path("testbed.yaml")
        ).expanduser().resolve()
        steps.append(
            Step(
                name="o1",
                title="O1: remove the gNB authorisations from the SMO",
                commands=(
                    Command(
                        argv=(
                            sys.executable,
                            "-m",
                            "runner",
                            "--config",
                            str(config_path),
                            "o1",
                            "deregister",
                        ),
                        cwd=REPO,
                        ignore_failure=True,
                        note="only entries this runner owns are deleted",
                    ),
                ),
            )
        )

    for pair in reversed(plan.pairs):
        if pair.pair.gnb.simulated:
            continue
        gnb_ns = pair.pair.gnb.namespace
        if pair.pair.gnb.is_split:
            steps.append(_split_gnb_teardown(pair))
            continue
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


def build_destroy_all(
    found: discover.Inventory,
    *,
    rappmanager_url: str | None = None,
    config_path: Path | None = None,
) -> DeployPlan:
    """Teardown of what is ACTUALLY deployed, with no config file involved.

    ``destroy`` removes what a config file describes.  That is right while the
    file still matches the deployment and useless the moment it does not --
    which is the case both at a scenario switch and after any edit to a config
    that is already applied: the objects that are live were named by the file
    as it was WHEN THEY WERE CREATED (a split gNB is three releases where a
    monolithic one is ``ocudu-gnb``; the transport, the simulated fleets, NORI,
    the CCC xApp and the rApp each exist in some files and not others).

    So the input is an inventory read back from the cluster
    (:mod:`runner.discover`), and the output is one step per object found, in
    the reverse of the deploy order.  Nothing here depends on which file is
    passed -- or on any file at all.
    """
    steps: list[Step] = [_argo_teardown_step()]

    for family in discover.TEARDOWN_ORDER:
        if family == "rapp":
            steps += _rapp_teardown_steps(found, rappmanager_url)
        elif family == "xapp":
            for release in found.of_family("xapp"):
                steps.append(
                    Step(
                        name=release.label,
                        title=f"xApp {release.name}: uninstall ({release.namespace})",
                        commands=(
                            Command(
                                argv=(
                                    "dms_cli",
                                    "uninstall",
                                    release.name,
                                    release.namespace,
                                ),
                                ignore_failure=True,
                            ),
                        ),
                    )
                )
        elif family == "nori":
            # NORI is a plain Deployment the runner applies itself, so it is
            # found by its label, not by a chart.
            for item in found.of_kind("Deployment"):
                steps.append(
                    Step(
                        name=f"deployment-{item.name}",
                        title=f"{item.namespace}/{item.name}: delete the Deployment",
                        commands=(
                            Command(
                                argv=(
                                    "kubectl",
                                    "-n",
                                    item.namespace,
                                    "delete",
                                    "deployment",
                                    item.name,
                                    "--ignore-not-found",
                                ),
                            ),
                        ),
                    )
                )
        elif family == "o1":
            steps.append(_o1_deregister_all_step(config_path))
        elif family == "gnb":
            for name, releases in _group_releases(found.of_family("gnb")):
                steps.append(_uninstall_step(name, releases, family))
            if found.nads:
                steps.append(_gnb_nads_step(found.nads))
        elif family == "nic":
            for namespace, name in _labelled_workloads(found):
                steps.append(
                    Step(
                        name=f"daemonset-{name}",
                        title=(
                            f"{namespace}/{name}: delete the DaemonSet and its ConfigMap"
                        ),
                        commands=(
                            Command(
                                argv=(
                                    "kubectl",
                                    "-n",
                                    namespace,
                                    "delete",
                                    "daemonset,configmap",
                                    name,
                                    "--ignore-not-found",
                                ),
                                ignore_failure=True,
                                note="the NIC keeps its current settings: no attempt "
                                "is made to undo them",
                            ),
                        ),
                    )
                )
        else:
            for name, releases in _group_releases(found.of_family(family)):
                steps.append(_uninstall_step(name, releases, family))

    return DeployPlan(steps=tuple(steps))


#: How a discovered release is described, per family.
_FAMILY_TITLES: Mapping[str, str] = {
    "core": "core",
    "gnb": "gNB release",
    "ptp": "PTP",
    "sim": "simulated RAN",
    "transport": "transport",
}


def _group_releases(
    releases: Sequence[discover.Release],
) -> tuple[tuple[str, tuple[discover.Release, ...]], ...]:
    """A family's releases, grouped by name, keeping the order they came in.

    One simulated fleet is one release NAME per namespace (``ueransim-core1`` in
    ``sim`` and ``sim-direct``), so grouping keeps the step names unique and the
    teardown of one fleet one step.
    """
    grouped: dict[str, list[discover.Release]] = {}
    for release in releases:
        grouped.setdefault(release.name, []).append(release)
    return tuple((name, tuple(group)) for name, group in grouped.items())


def _uninstall_step(
    name: str, releases: Sequence[discover.Release], family: str
) -> Step:
    """One discovered helm release (or the same name in several namespaces)."""
    what = _FAMILY_TITLES.get(family, family)
    namespaces = ", ".join(release.namespace for release in releases)
    return Step(
        name=f"{family}-{name}",
        title=f"{what} {name}: uninstall ({namespaces})",
        commands=tuple(
            Command(
                argv=("helm", "uninstall", release.name, "-n", release.namespace),
                ignore_failure=True,
            )
            for release in releases
        ),
    )


def _labelled_workloads(
    found: discover.Inventory,
) -> tuple[tuple[str, str], ...]:
    """The DaemonSet/ConfigMap pairs the runner applied itself, deduplicated.

    The NIC prep is one ConfigMap plus one DaemonSet of the same name, and a
    single `kubectl delete daemonset,configmap <name>` removes both -- so the
    two labelled objects must not become two steps.
    """
    found_names: list[tuple[str, str]] = []
    for item in found.labelled:
        if item.kind not in ("DaemonSet", "ConfigMap"):
            continue
        key = (item.namespace, item.name)
        if key not in found_names:
            found_names.append(key)
    return tuple(found_names)


def _gnb_nads_step(nads: tuple[tuple[str, str], ...]) -> Step:
    """The gNB NADs: applied by the runner, so no chart release owns them."""
    by_namespace: dict[str, list[str]] = {}
    for namespace, name in nads:
        by_namespace.setdefault(namespace, []).append(name)
    commands = tuple(
        Command(
            argv=(
                "kubectl",
                "-n",
                namespace,
                "delete",
                "network-attachment-definitions",
                *sorted(by_namespace[namespace]),
                "--ignore-not-found",
            ),
            ignore_failure=True,
            note="NAD cleanup: a stale NAD makes a later pod attach to an old IP",
        )
        for namespace in sorted(by_namespace)
    )
    return Step(name="gnb-nads", title="gNB NADs: delete", commands=commands)


def _rapp_teardown_steps(
    found: discover.Inventory, rappmanager_url: str | None
) -> list[Step]:
    """One step per rApp the rAppManager reported.

    The guard talks to the rAppManager's own API instead of ``rappctl``: the
    tool needs the staged tree of the scenario that deployed the rApp, which a
    config-independent teardown may not have (or may have for the wrong
    package).  It deletes the instance, deprimes, deletes the package and
    verifies, which is what the tool would have done.
    """
    if not rappmanager_url:
        return []
    steps: list[Step] = []
    for rapp in found.rapps:
        commands = tuple(
            Command(
                argv=(
                    "bash",
                    "-c",
                    _RAPP_ABSENT_QUERY,
                    "rapp-absent",
                    rappmanager_url,
                    rapp.name,
                    instance,
                ),
                ignore_failure=True,
                note="delete the instance, deprime and delete the package, then verify",
            )
            for instance in (rapp.instances or ("",))
        )
        steps.append(
            Step(
                name=f"rapp-{rapp.name}",
                title=f"rApp {rapp.name}: undeploy and delete the package",
                commands=commands,
            )
        )
    return steps


def _argo_teardown_step() -> Step:
    """The Argo teardown, shared by `destroy` and `destroy-all`.

    Always first: the reconcile loop would otherwise re-apply what the rest of
    the plan removes.  The script passes ``--ignore-not-found`` to every
    delete, so it is safe on a cluster where nothing was ever applied.
    """
    return Step(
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


def _o1_deregister_all_step(config_path: Path | None) -> Step:
    """One call removes every ``ocudu-`` authorisation the runner owns.

    ``--all`` ignores the devices a config names, which is what a
    config-independent teardown needs.  A config path is still passed because
    the CLI loads one to start; its contents do not matter for this action.
    """
    return Step(
        name="o1",
        title="O1: remove every ocudu- authorisation from the SMO",
        commands=(
            Command(
                argv=(
                    sys.executable,
                    "-m",
                    "runner",
                    "--config",
                    str(Path(config_path or "testbed.yaml").expanduser().resolve()),
                    "o1",
                    "deregister",
                    "--all",
                ),
                cwd=REPO,
                ignore_failure=True,
                note="every ocudu- entry this runner owns; other users' entries "
                "are left alone",
            ),
        ),
    )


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


def _du_slices(gnb) -> str:
    """The scenario's DU slices in the post-renderers' `sst:min:max:ded:prio` form.

    Same ratios as the non-O1 `config.cell_cfg.slicing` in the chart's values:
    every slice is best-effort over the whole cell (`min = max = 100`, dedicated
    at the minimum OCUDU accepts: `--ded_prb_policy_ratio` is range [1, 100], a
    0 aborts the gNB at start-up), so no slice is capped at its `min` ratio.
    Only the DU slice list is injected at deploy time; the CU-CP's
    ``tai_slice_support_list`` comes from the datastore's RRMPolicyRatio
    members, which the adapter renders itself.
    """
    return ";".join(f"{sst}:100:100:1:10" for sst in gnb.radio.slices)


def _gnb_step(
    pair,
    outdir: Path,
    *,
    e2term_addr: str | None,
    e2term_port: str = E2TERM_PORT,
    call_home: str | None = None,
) -> Step:
    gnb = pair.pair.gnb
    values = outdir / "gnb" / gnb.id / "values.yaml"
    nads = outdir / "gnb" / gnb.id / "nads.yaml"
    # Chart, release and deployment names follow the implementation, not a
    # constant: `kind` in the config selects them (see render/gnb.PROFILES).
    gnb_profile = gnb_profile_for(gnb.kind)

    env: dict[str, str] = {
        # The adapter projects only the first DU RRM member, so the site slice
        # list is the one datastore fact the post-renderer still supplies
        # (same ratios as the non-O1 config's cell_cfg.slicing).
        "OCUDU_O1_DU_SLICES": _du_slices(gnb),
    }
    if call_home:
        env["OCUDU_O1_CALLHOME"] = call_home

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
                note="the post-renderer installs the site entrypoint and the DU slice list",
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


def _o1_step(plan: AddressPlan) -> Step:
    """Authorise the deployed gNB functions in the SMO (O1 call home).

    Runs after the radios: it reads the NETCONF password the gNB step stored and
    creates one host key per function, then registers each with SDNC.
    Re-running is a no-op — an existing key is never rotated, because the SMO is
    already authorised against it.
    """
    config_path = (plan.testbed.source or Path("testbed.yaml")).expanduser().resolve()
    return Step(
        name="o1",
        title=(
            "O1: authorise the gNB functions in the SMO "
            f"({o1_mod.SMO_NAMESPACE}/{o1_mod.SDNC_SERVICE})"
        ),
        commands=(
            Command(
                argv=(
                    sys.executable,
                    "-m",
                    "runner",
                    "--config",
                    str(config_path),
                    "o1",
                    "register",
                ),
                cwd=REPO,
                note=(
                    "one host key per function (kept in a Secret) + one "
                    "allow-list entry each; stale entries are removed"
                ),
            ),
        ),
    )


def _split_gnb_step(
    pair,
    outdir: Path,
    *,
    e2term_addr: str | None,
    e2term_port: str = E2TERM_PORT,
    call_home: str | None = None,
) -> Step:
    """One gNB, three releases, started in dependency order.

    The order is not cosmetic: the DU dials the CU-CP's F1-C endpoint at
    start-up, the CU-UP dials the CU-CP's E1 endpoint, and the DU sends uplink
    F1-U to the CU-UP.  Starting them the other way round leaves every function
    retrying a peer that is not listening yet, and the DU ends up with no cell.
    Each release is waited for before the next is installed, so the first
    failure is the one reported.
    """
    gnb = pair.pair.gnb
    base = outdir / "gnb" / gnb.id
    commands: list[Command] = [
        Command(
            argv=("kubectl", "apply", "-f", str(base / "nads.yaml")),
            note="NADs must exist before the pods: the CNI never retries",
        ),
        # One Secret for all three functions: each netconf-server sidecar
        # authenticates root with it, and the O1 adapter passes the same value to
        # its NETCONF client.  Created once, never rotated.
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
    ]
    for entry in split_render.components(pair):
        env: dict[str, str] = {
            # Which function this render is: selects the entrypoint override and
            # (for the DU) the slice list, see post-render-split.py.
            "OCUDU_SPLIT_PROFILE": entry.profile,
        }
        if entry.role == "du":
            env["OCUDU_O1_DU_SLICES"] = _du_slices(gnb)
        if call_home:
            env["OCUDU_O1_CALLHOME"] = call_home
        commands.append(
            Command(
                argv=(
                    "helm",
                    "upgrade",
                    "--install",
                    entry.name,
                    f"./{GNB_CHART_SUBDIR}/{entry.chart}",
                    "-n",
                    gnb.namespace,
                    # The chart's O1 base: sidecars, datastore ConfigMap,
                    # NETCONF user/password and image defaults. The rendered
                    # file below overrides the site-specific parts (image tag,
                    # datastore, node ports, per-function paths).
                    "-f",
                    f"./{GNB_CHART_SUBDIR}/{entry.chart}/values-o1.yaml",
                    "-f",
                    str(base / entry.values_path),
                    "--post-renderer",
                    "./post-render-split.py",
                ),
                cwd=GNB_DIR,
                env=env,
                note=f"{entry.role}: native O1 ({entry.profile}), E2 from the datastore",
            )
        )
        commands.append(
            Command(
                argv=(
                    "kubectl",
                    "-n",
                    gnb.namespace,
                    "rollout",
                    "status",
                    f"deployment/{entry.deploy}",
                    f"--timeout={HELM_TIMEOUT}",
                ),
                note="the next function dials this one, so it has to be up first",
            )
        )
    return Step(
        name=f"gnb-{gnb.id}",
        title=(
            f"gNB {gnb.id}: NADs + split OCUDU (CU-CP@{gnb.cu_cp_node}, "
            f"CU-UP@{gnb.cu_up_node}, DU@{gnb.du_node}) in {gnb.namespace} "
            f"(core {pair.pair.core.id})"
        ),
        commands=tuple(commands),
    )


def _split_gnb_teardown(pair) -> Step:
    """Uninstall the three releases in reverse start order, then the NADs."""
    gnb = pair.pair.gnb
    releases = [entry.name for entry in reversed(split_render.components(pair))]
    return Step(
        name=f"gnb-{gnb.id}",
        title=f"gNB {gnb.id}: uninstall the split CU/DU releases + delete NADs",
        commands=tuple(
            [
                Command(
                    argv=("helm", "uninstall", release, "-n", gnb.namespace),
                    ignore_failure=True,
                )
                for release in releases
            ]
            + [
                Command(
                    argv=(
                        "kubectl",
                        "-n",
                        gnb.namespace,
                        "delete",
                        "network-attachment-definitions",
                        "ocudu-gnb-n2",
                        "ocudu-gnb-n3",
                        "--ignore-not-found",
                    ),
                    ignore_failure=True,
                    note="NAD cleanup: a stale NAD makes a later pod attach to an old IP",
                )
            ]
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


def _rapps_step(
    plan: AddressPlan,
    outdir: Path,
    *,
    rapps: dict[str, Any] | None = None,
    base_url: str | None = None,
) -> Step:
    """Package each rApp and hand it to the rAppManager.

    Two commands per rApp, the same shape as the xApp step: an ``uninstall``
    whose absence is not an error, then an ``install`` that packages the patched
    tree into a CSAR, uploads it, primes it, creates an instance and deploys it.
    A third command then waits for the Deployment the ACM creates.

    The lifecycle is driven by the rApp repo's own ``rappctl`` rather than by
    re-implementing the rAppManager API here, for the same reason the xApps use
    ``dms_cli``: the tool owns the resume state, and a hand-rolled sequence
    would be a second implementation to keep in step with the API.

    The ``uninstall`` first is not just tidiness: the rAppManager's deploy CREATES
    an automation-composition instance in the ACM, and a deploy that fails leaves
    it behind holding the element UUID, so the next attempt is rejected with
    ``UUID already used`` (hit live).  Removing the rApp deletes the ACM instance
    and makes the cycle repeatable.

    ``rappctl install`` is retried because the ACM primes the composition
    definition asynchronously (202) and the rAppManager creates the instance
    immediately: on a cold definition the ACM answers 400
    ``ServiceTemplate.state "PRIMING" INVALID``.

    ``base_url`` is the manager endpoint resolved from the cluster (see
    :func:`runner.preflight.resolve_rappmanager`).  It is passed explicitly
    because ``rappctl``'s own discovery looks for a Service named
    ``rappmanager-exposed`` and falls back to ``:<port 8080>`` when the install
    spells it ``rappmanager`` instead -- a fallback that dials the wrong port.
    """
    manifest: dict[str, Any] = (
        rapps
        if rapps is not None
        else json.loads(
            (outdir / "rapps" / "manifest.json").read_text(encoding="utf-8")
        )
    )
    commands: list[Command] = []
    manager_env = {"RAPP_MANAGER_HOST": plan.testbed.cluster.access_ip}
    for name in plan.testbed.rapps:
        entry = manifest[name]
        # Staged (not the submodule): the patched values live next to a copy of
        # `rappctl`, which keeps its resume state inside that same directory.
        stage = rapps_render.stage(entry, outdir)
        package = stage / entry["package"]
        lifecycle = ("bash", str(stage / "rappctl"))
        # An instance id recorded by an earlier run is what lets `uninstall`
        # undeploy before deleting; the rAppManager refuses to delete an rApp
        # that still has one.
        instance_id = rapps_render.state_value(entry, outdir, "instance_id")

        uninstall = [
            *lifecycle,
            "uninstall",
            "--rapp-id",
            entry["rapp_id"],
            "--app-dir",
            str(package),
        ]
        if instance_id:
            uninstall += ["--instance-id", instance_id]
        if base_url:
            uninstall += ["--base-url", base_url]
        commands.append(
            Command(
                argv=tuple(uninstall),
                cwd=stage,
                env=manager_env,
                ignore_failure=True,
                note=f"{name}: remove a previous deployment of {entry['rapp_id']}",
            )
        )
        if base_url:
            commands.append(
                Command(
                    argv=(
                        "bash",
                        "-c",
                        _RAPP_ABSENT_QUERY,
                        "rapp-absent",
                        base_url,
                        entry["rapp_id"],
                        instance_id or "",
                    ),
                    # No `ignore_failure`: if the package cannot be removed the
                    # install below cannot succeed either, and a clear message
                    # here beats an "already exists" from rappctl.
                    note=f"{name}: make sure the package is gone (works from a "
                    f"half-failed deploy too)",
                )
            )
        install = [
            *lifecycle,
            "install",
            "--rapp-id",
            entry["rapp_id"],
            "--app-dir",
            str(package),
        ]
        if base_url:
            install += ["--base-url", base_url]
        commands.append(
            Command(
                argv=tuple(install),
                cwd=stage,
                env=manager_env,
                note=(
                    f"{name}: package {entry['package']}.csar, upload, prime and deploy "
                    f"(chart {entry['chart']} {entry['version']}, image {entry['image']})"
                ),
                # The rAppManager primes the ACM definition ASYNCHRONOUSLY (202)
                # and then creates the composition instance immediately, so on a
                # cold definition the ACM answers 400 `ServiceTemplate.state
                # "PRIMING" INVALID` -- observed live, ~1 s before the
                # participants' PRIME_ACK.  `rappctl` resumes from its state
                # file, so a retry picks up exactly at the deploy step instead of
                # re-uploading anything.
                retries=RAPP_INSTALL_RETRIES,
                retry_delay=RAPP_INSTALL_RETRY_DELAY,
            )
        )
        commands.append(
            Command(
                argv=(
                    "bash",
                    "-c",
                    _RAPP_READY_QUERY,
                    "rapp-ready",
                    entry["namespace"],
                    entry["release"],
                ),
                note=(
                    f"{name}: wait for the Deployment the ACM creates "
                    f"({entry['namespace']}/{entry['release']})"
                ),
            )
        )
    return Step(
        name="rapps",
        title=(
            f"rApps: {', '.join(plan.testbed.rapps)} via the Non-Rt RIC "
            f"rAppManager in {rapps_render.RAPP_NAMESPACE}"
        ),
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
            attempt = 0
            while True:
                try:
                    sh.run(
                        command.argv,
                        note=command.note or None,
                        check=not command.ignore_failure,
                        env=command.env or None,
                        cwd=command.cwd,
                    )
                    break
                except StepError as exc:
                    attempt += 1
                    if attempt > command.retries:
                        raise StepError(f"[{step.name}] {exc}") from exc
                    # Only commands that RESUME are given retries, so a delay is
                    # always productive; dry runs never sleep.
                    print(
                        f"  attempt {attempt}/{command.retries} failed; "
                        f"retrying in {command.retry_delay:g}s: {exc}"
                    )
                    if not sh.dry_run:
                        time.sleep(command.retry_delay)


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
