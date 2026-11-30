"""rApp packages, patched from the config.

An rApp is not a Helm value file the runner applies itself: it is a **CSAR**
(the TOSCA package produced by ``generate.sh``) that the Non-Rt RIC rAppManager
onboards, primes and deploys as a Helm release on the ACM's behalf.  So the site
specific facts have to be baked *into the package* before it is uploaded, in
three different places:

* the chart's ``values.yaml`` -- which registry the pod pulls its image from;
* ``Definitions/asd.yaml`` -- the artifact the rAppManager publishes, and the
  ChartMuseum it publishes it to;
* ``Files/Acm/instances/k8s-instance.json`` -- the namespace and repository the
  ACM uses when it deploys the chart.

Leaving them as they are is how an rApp deploys perfectly against the machine it
was written on and nowhere else: the CSAR carries ``10.10.61.41:32085`` and a
``10.10.61.41:32000`` image, so a different site gets a chart that cannot be
pulled and an artifact that cannot be resolved.  Every one of those addresses is
derived here from ``cluster.access_ip`` / ``cluster.registry``.

The patch is applied to a **staged copy** of the rApp repository (see
:func:`stage`), never to the submodule: the source tree stays pristine, and the
staging directory is also where ``rappctl`` keeps its resume state, so an
interrupted install can be picked up by the next ``apply``.
"""

from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..addressing import AddressPlan
from ..errors import RenderError

#: Namespace the rAppManager deploys rApp charts into.  Fixed here for the same
#: reason ``ricxapp`` is fixed for the xApps: the Non-Rt RIC install owns it, and
#: an rApp that named another one would be invisible to that install's gates.
RAPP_NAMESPACE = "nonrtric"

#: Files copied into the staging tree are ignored if they are build output of a
#: previous packaging run, so a stale CSAR or chart archive can never be uploaded.
_STAGE_IGNORE = (".git", "*.csar", "*.tgz")

#: Namespace for the derived ACM element UUIDs (see :func:`_rebind_element_ids`).
#: Arbitrary, but FIXED: the point is that one rApp always renders the same ids
#: and two different rApps never share one.
_ELEMENT_NAMESPACE = uuid.UUID("f1c1a5f9-3b5e-4e0a-9d1c-2b6f7a8c9d10")


@dataclass(frozen=True)
class Layout:
    """Where the parts of one rApp package live, relative to the rApp repo.

    All four paths are package conventions, not site data: they only differ per
    rApp, so they are a table rather than config.
    """

    #: Directory under ``rapps/``.
    source: str
    #: Directory packaged into the CSAR.  Its basename is also the rApp id the
    #: rAppManager API addresses (``/rapps/<id>``).
    package: str
    #: Helm chart directory, relative to ``<package>``.
    chart: str
    #: Application Service Descriptor, relative to ``<package>``.
    asd: str
    #: ACM instance (namespace + chart repository), relative to ``<package>``.
    instance: str


RAPP_LAYOUTS: dict[str, Layout] = {
    "slicing": Layout(
        source="slicing-rapp",
        package="rapp-slicing",
        chart="Artifacts/Deployment/HELM/slicing-rapp-chart",
        asd="Definitions/asd.yaml",
        instance="Files/Acm/instances/k8s-instance.json",
    )
}


def rapps_root() -> Path:
    return Path(__file__).resolve().parents[2] / "rapps"


def render(plan: AddressPlan) -> dict[str, Any]:
    """Return ``{rapp id: {descriptor fields}}`` for every enabled rApp.

    ``files`` maps a path relative to the staging root to the patched text the
    step must write there, so the deployment is reproducible from the rendered
    manifest alone.
    """
    cluster = plan.testbed.cluster
    # The rAppManager publishes the chart to ChartMuseum itself and then tells
    # the ACM to deploy from it, so both addresses must be the SAME reachable
    # one -- derived from the two config values, never typed.
    portal = f"http://{cluster.access_ip}:{cluster.chartmuseum_port}"

    out: dict[str, Any] = {}
    for name in plan.testbed.rapps:
        layout = RAPP_LAYOUTS.get(name)
        if layout is None:  # pragma: no cover - guarded by config validation
            raise RenderError(f"unknown rApp {name!r}")

        root = rapps_root() / layout.source
        package = root / layout.package
        chart_dir = package / layout.chart
        chart_file = chart_dir / "Chart.yaml"
        if not chart_file.exists():  # pragma: no cover - repo layout guard
            raise RenderError(f"{chart_file}: rApp chart not found")
        if not (root / "rappctl").exists():  # pragma: no cover - repo layout guard
            raise RenderError(f"{root}/rappctl: rApp lifecycle tool not found")

        chart = _load_yaml(chart_file)
        chart_name = _as_text(chart.get("name"), f"{chart_file}: name")
        version = _as_text(chart.get("version"), f"{chart_file}: version")

        values = _load_yaml(chart_dir / "values.yaml")
        image_block = values.get("image")
        if not isinstance(image_block, dict):  # pragma: no cover - chart guard
            raise RenderError(f"{chart_dir}/values.yaml: no `image` block")
        repository = _rehost_registry(
            _as_text(image_block.get("repository"), "image.repository"),
            cluster.registry,
        )
        tag = str(image_block.get("tag") or chart.get("appVersion") or "latest")
        image_block["repository"] = repository
        image_block["tag"] = tag

        asd = _load_yaml(package / layout.asd)
        # `generate.sh` runs `helm package` from the HELM directory, so the
        # archive lands NEXT TO the chart directory, named after the CHART.
        artifact_file = f"{Path(layout.chart).parent}/{chart_name}-{version}.tgz"
        _patch_asd(asd, package / layout.asd, artifact_file, portal)

        instance = json.loads((package / layout.instance).read_text(encoding="utf-8"))
        release = _patch_instance(
            instance,
            package / layout.instance,
            chart_name=chart_name,
            version=version,
            portal=portal,
        )
        _rebind_element_ids(instance, package / layout.instance, layout.package)

        out[name] = {
            "id": name,
            "source": str(root),
            "package": layout.package,
            # The rAppManager knows the package by the directory name it was
            # uploaded under, which is what `rappctl --rapp-id` defaults to.
            "rapp_id": layout.package,
            "namespace": RAPP_NAMESPACE,
            "release": release,
            "chart": chart_name,
            "version": version,
            "image": f"{repository}:{tag}",
            "chartmuseum": portal,
            "files": {
                f"{layout.package}/{layout.chart}/values.yaml": _dump_yaml(values),
                f"{layout.package}/{layout.asd}": _dump_yaml(asd),
                f"{layout.package}/{layout.instance}": json.dumps(instance, indent=2)
                + "\n",
            },
        }
    return out


def stage(entry: dict[str, Any], outdir: str | Path) -> Path:
    """Materialise the patched rApp repo and return its directory.

    ``copytree(dirs_exist_ok=True)`` on purpose: the directory also holds
    ``.rappctl-state``, the resume checkpoint an interrupted ``install`` or
    ``uninstall`` needs on the next run.  Wiping the tree would forget the
    instance id and turn a teardown into one that cannot find its own release.
    """
    dest = Path(outdir) / "rapps" / entry["id"]
    source = Path(entry["source"])
    if not source.is_dir():  # pragma: no cover - repo layout guard
        raise RenderError(f"{source}: rApp repository not found (submodule missing?)")
    shutil.copytree(
        source,
        dest,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(*_STAGE_IGNORE),
    )
    for relpath, content in entry["files"].items():
        target = dest / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return dest


def state_value(entry: dict[str, Any], outdir: str | Path, key: str) -> str | None:
    """Read one value from the staged ``.rappctl-state``, if there is one.

    The teardown needs the instance id that ``install`` recorded; reading it
    here (and putting it on the command line) keeps ``plan``/``destroy``
    reproducible instead of asking ``rappctl`` to guess from a file it may not
    have written in this run.
    """
    state = Path(outdir) / "rapps" / entry["id"] / ".rappctl-state"
    if not state.exists():
        return None
    for line in state.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.strip() == key and value.strip():
            return value.strip()
    return None


def _patch_asd(
    asd: dict[str, Any], where: Path, artifact_file: str, portal: str
) -> None:
    """Point every deployment artifact at the chart this run packages."""
    try:
        node = asd["topology_template"]["node_templates"]["applicationServiceDescriptor"]
    except (KeyError, TypeError):  # pragma: no cover - descriptor guard
        raise RenderError(
            f"{where}: no topology_template.node_templates."
            f"applicationServiceDescriptor"
        ) from None
    artifacts = node.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:  # pragma: no cover
        raise RenderError(f"{where}: the descriptor declares no artifact")
    for name, artifact in artifacts.items():
        if not isinstance(artifact, dict):  # pragma: no cover - descriptor guard
            continue
        artifact["file"] = artifact_file
        properties = artifact.setdefault("properties", {})
        properties["target_server_uri"] = f"{portal}/api/charts"
        # `target_server` stays `chartmuseum`: the rAppManager resolves the
        # repository kind from it, not from the URL.


def _rebind_element_ids(
    instance: dict[str, Any], where: Path, rapp_id: str
) -> None:
    """Give this rApp its own automation-composition element UUIDs.

    The ACM keys every automation-composition ELEMENT by a UUID that is unique
    across the whole cluster, not per composition.  rApp packages generated from
    the same template therefore carry the same constant, and the second one to
    deploy is rejected with ``UUID already used`` -- observed live, where the
    stock `rapp-hello-world` (deployed first) owned ``d7be552e-...`` and every
    attempt at this rApp failed on exactly that id.

    Deriving the id from the rApp id instead is deterministic (re-renders keep
    the same UUIDs, so a redeploy is still idempotent) and collision-free
    between rApps.
    """
    elements = instance.get("elements")
    if not isinstance(elements, dict) or not elements:  # pragma: no cover
        raise RenderError(f"{where}: the ACM instance declares no element")
    rebound: dict[str, Any] = {}
    for key, element in elements.items():
        if not isinstance(element, dict):  # pragma: no cover - descriptor guard
            raise RenderError(f"{where}: element {key!r} is not an object")
        new_id = str(uuid.uuid5(_ELEMENT_NAMESPACE, f"{rapp_id}/{key}"))
        element["id"] = new_id
        rebound[new_id] = element
    instance["elements"] = rebound


def _patch_instance(
    instance: dict[str, Any],
    where: Path,
    *,
    chart_name: str,
    version: str,
    portal: str,
) -> str:
    """Point the ACM at the packaged chart; return the release name."""
    elements = instance.get("elements")
    if not isinstance(elements, dict) or not elements:  # pragma: no cover
        raise RenderError(f"{where}: the ACM instance declares no element")
    release = ""
    for element in elements.values():
        if not isinstance(element, dict):  # pragma: no cover - descriptor guard
            continue
        chart = (element.get("properties") or {}).get("chart")
        if not isinstance(chart, dict):  # pragma: no cover - descriptor guard
            continue
        chart["chartId"] = {"name": chart_name, "version": version}
        chart["namespace"] = RAPP_NAMESPACE
        repository = chart.setdefault("repository", {})
        repository["address"] = portal
        release = str(chart.get("releaseName") or chart_name)
    if not release:  # pragma: no cover - descriptor guard
        raise RenderError(f"{where}: no `properties.chart` to patch")
    return release


def _rehost_registry(repository: str, registry: str) -> str:
    """Move an image repository onto this cluster's registry.

    Only the path under the registry is kept: the image name is a property of
    the rApp, the registry is a property of the site.
    """
    name = repository.split("/", 1)[1] if "/" in repository else repository
    if not name:  # pragma: no cover - chart guard
        raise RenderError(f"image.repository {repository!r} has no image name")
    return f"{registry}/{name}"


def _load_yaml(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):  # pragma: no cover - descriptor guard
        raise RenderError(f"{path}: expected a YAML mapping")
    return document


def _dump_yaml(document: dict[str, Any]) -> str:
    return yaml.safe_dump(document, sort_keys=False, default_flow_style=False)


def _as_text(value: Any, where: str) -> str:
    if not isinstance(value, (str, int, float)) or str(value).strip() == "":
        raise RenderError(f"{where}: expected a non-empty value, got {value!r}")
    return str(value).strip()
