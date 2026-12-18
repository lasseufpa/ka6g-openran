"""What the runner has actually left in the cluster, read back from it.

``destroy`` removes what a config file describes.  That is enough while the
file still matches the deployment, and useless the moment it does not -- and a
scenario switch or a mid-flight edit is exactly that case: the objects that are
live were named by the file as it was WHEN THEY WERE APPLIED.

So ``destroy-all`` does not ask a file, it asks the cluster, and it recognises
the runner's objects by the two things the runner itself controls:

* the **chart family** of a helm release (``ocudu-gnb``, ``ocudu-cu-cp``,
  ``open5gs``, ``mininet`` ...): every release the runner installs comes from
  one of the charts in :data:`CHART_FAMILIES`;
* the **label** the runner puts on the objects it applies itself
  (``app.kubernetes.io/part-of=ka6g-testbed``): the NORI Deployment and the NIC
  prep DaemonSet/ConfigMap.

Two families cannot be found that way and are read from APIs instead:

* the gNB NADs are applied by the runner (not owned by a chart), so they are
  looked up by name;
* rApps live in the rAppManager, so they are listed from its own API --
  restricted to the rApp ids this repository packages, so an rApp somebody else
  installed is never touched.

**A new chart the runner starts deploying must be added to
:data:`CHART_FAMILIES`**, or ``destroy-all`` will not see it.  That is the
price of not trusting a file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterator

from .errors import StepError
from .sh import Runner

#: The label the runner puts on the objects it applies itself (as opposed to
#: the ones a chart owns).
PART_OF = "app.kubernetes.io/part-of"
PART_OF_VALUE = "ka6g-testbed"

#: Chart name -> family.  The version is stripped from ``helm list``'s
#: ``chart`` field before the lookup, so these are chart NAMES.
CHART_FAMILIES: dict[str, str] = {
    # the core
    "open5gs": "core",
    # the gNB, in both shapes: one monolithic release, or three per function
    "ocudu-gnb": "gnb",
    "ocudu-cu-cp": "gnb",
    "ocudu-cu-up": "gnb",
    "ocudu-du": "gnb",
    # the emulated transport
    "onos": "transport",
    "mininet": "transport",
    # the simulated fleet
    "ka6g-ueransim": "sim",
    "ueransim": "sim",
    # PTP (deployed from the chart repo, one release per node/interface)
    "linuxptp": "ptp",
    # xApps: the chart name IS the name `dms_cli` takes (not the config id)
    "hw-python": "xapp",
    "ccc-python": "xapp",
}

#: The order the steps of a config-independent teardown are emitted in.
#: Reverse of the deploy order that `build_deploy` uses, which is the order the
#: charts impose: Argo first (it is the loop that would fight the teardown),
#: the rApp before the xApp that consumes its policies, NORI before the gNB it
#: shares a namespace with, and the transport last.
TEARDOWN_ORDER: tuple[str, ...] = (
    "rapp",
    "xapp",
    "nori",
    "o1",
    "gnb",
    "ptp",
    "nic",
    "sim",
    "core",
    "transport",
)

#: Inside a family, which release goes first.  A split gNB is deployed
#: cu-cp -> cu-up -> du, so it is removed du -> cu-up -> cu-cp; the monolithic
#: release has to suffix at all and no ordering constraint against them.
_GNB_SUFFIX_ORDER: tuple[str, ...] = ("-du", "-cu-up", "-cu-cp")

#: Objects the runner applies itself, by the names it gives them.
GNB_NADS: tuple[str, ...] = ("ocudu-gnb-n2", "ocudu-gnb-n3")


@dataclass(frozen=True)
class Release:
    """One helm release that belongs to the runner, with its family."""

    name: str
    namespace: str
    chart: str
    family: str

    @property
    def label(self) -> str:
        """What the step is called: ``<family>-<release>``."""
        return f"{self.family}-{self.name}"


@dataclass(frozen=True)
class Labelled:
    """An object the runner applied itself, found by its label."""

    kind: str  # Deployment | DaemonSet | ConfigMap
    namespace: str
    name: str


@dataclass(frozen=True)
class Rapp:
    """An rApp the rAppManager reports, with the instance ids it holds."""

    name: str
    instances: tuple[str, ...]


@dataclass(frozen=True)
class Inventory:
    """Everything the runner has left in the cluster."""

    releases: tuple[Release, ...] = ()
    labelled: tuple[Labelled, ...] = ()
    nads: tuple[tuple[str, str], ...] = ()  # (namespace, name)
    rapps: tuple[Rapp, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.releases or self.labelled or self.nads or self.rapps)

    def of_family(self, family: str) -> tuple[Release, ...]:
        """Releases of one family, in the order they must be removed."""
        found = [release for release in self.releases if release.family == family]
        return tuple(sorted(found, key=_inside_family_order))

    def of_kind(self, kind: str) -> tuple[Labelled, ...]:
        return tuple(item for item in self.labelled if item.kind == kind)


def _inside_family_order(release: Release) -> tuple[int, str]:
    if release.family == "gnb":
        for index, suffix in enumerate(_GNB_SUFFIX_ORDER):
            if release.name.endswith(suffix):
                return index, release.name
        return len(_GNB_SUFFIX_ORDER), release.name  # the monolithic release
    if release.family == "transport":
        # `mininet` before `onos`: the topology is rebuilt at pod start, so
        # taking the controller down first leaves the switches orphaned.
        return (0 if release.chart == "mininet" else 1), release.name
    return 0, release.name


def _json(command: list[str], sh: Runner, what: str) -> Any:
    raw = sh.capture(command, check=False)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StepError(f"could not read {what}: {exc}") from exc


def releases(sh: Runner) -> tuple[Release, ...]:
    """Every helm release whose chart is one of the runner's own."""
    listed = _json(["helm", "list", "-A", "-o", "json"], sh, "the helm release list")
    found: list[Release] = []
    for row in listed if isinstance(listed, list) else []:
        chart = str(row.get("chart") or "")
        base = chart.rsplit("-", 1)[0]  # drop the chart version
        family = CHART_FAMILIES.get(base)
        if family is None:
            continue
        found.append(
            Release(
                name=str(row.get("name") or ""),
                namespace=str(row.get("namespace") or ""),
                chart=base,
                family=family,
            )
        )
    return tuple(found)


def labelled(sh: Runner) -> tuple[Labelled, ...]:
    """The objects the runner applied itself, found by the runner's label."""
    document = _json(
        [
            "kubectl",
            "get",
            "deployments,daemonsets,configmaps",
            "-A",
            "-l",
            f"{PART_OF}={PART_OF_VALUE}",
            "-o",
            "json",
        ],
        sh,
        "the labelled objects",
    )
    found: list[Labelled] = []
    for item in (document or {}).get("items") or []:
        metadata = item.get("metadata") or {}
        found.append(
            Labelled(
                kind=str(item.get("kind") or ""),
                namespace=str(metadata.get("namespace") or ""),
                name=str(metadata.get("name") or ""),
            )
        )
    return tuple(found)


def gnb_nads(sh: Runner) -> tuple[tuple[str, str], ...]:
    """The gNB NADs: applied by the runner, so no chart owns them."""
    document = _json(
        ["kubectl", "get", "network-attachment-definitions", "-A", "-o", "json"],
        sh,
        "the NetworkAttachmentDefinitions",
    )
    found: list[tuple[str, str]] = []
    for item in (document or {}).get("items") or []:
        metadata = item.get("metadata") or {}
        name = str(metadata.get("name") or "")
        if name in GNB_NADS:
            found.append((str(metadata.get("namespace") or ""), name))
    return tuple(found)


def rapps(sh: Runner, base_url: str | None) -> tuple[Rapp, ...]:
    """The rApps this repository packages, as the rAppManager reports them.

    Only known rApp ids are returned: the rAppManager is shared, and an rApp
    somebody else installed must never be removed here.
    """
    if not base_url:
        return ()
    from .render.rapps import RAPP_LAYOUTS

    known = {layout.package for layout in RAPP_LAYOUTS.values()}
    raw = sh.capture(["curl", "-s", "-m", "10", f"{base_url}/rapps"], check=False)
    if not raw:
        return ()
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    found: list[Rapp] = []
    for row in rows if isinstance(rows, list) else []:
        name = str(row.get("name") or "")
        if name not in known:
            continue
        found.append(
            Rapp(name=name, instances=tuple((row.get("rappInstances") or {}).keys()))
        )
    return tuple(found)


def inventory(sh: Runner, rappmanager_url: str | None = None) -> Inventory:
    """Read the whole inventory out of the cluster (strictly read-only)."""
    return Inventory(
        releases=releases(sh),
        labelled=labelled(sh),
        nads=gnb_nads(sh),
        rapps=rapps(sh, rappmanager_url),
    )


def describe(found: Inventory) -> Iterator[str]:
    """One line per discovered object, for the command's own output."""
    for release in found.releases:
        yield f"release {release.namespace}/{release.name} ({release.chart})"
    for item in found.labelled:
        yield f"{item.kind} {item.namespace}/{item.name}"
    for namespace, name in found.nads:
        yield f"NetworkAttachmentDefinition {namespace}/{name}"
    for rapp in found.rapps:
        yield f"rApp {rapp.name} ({len(rapp.instances)} instance(s))"
