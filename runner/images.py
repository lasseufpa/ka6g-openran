"""Build and publish scenario-owned images that are absent from the registry."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .addressing import AddressPlan
from .errors import StepError
from .render import nic, nori, rapps, xapps
from .sh import Runner

REPO = Path(__file__).resolve().parents[1]
OPS_DIR = REPO / "ops"
NORI_DIR = REPO / "ran-helm-charts" / "nori" / "nori"
XAPP_DIRS = {
    "kpm": "kpm-python-xapp",
    "ccc": "ccc-python-x-app",
}

#: OCUDU sources, kept as submodules pinned to the build the site runs.  The
#: O1 sidecars are separate repositories (they are versioned by date, not by
#: OCUDU release), pinned to the commit the helm chart's values-o1.yaml names.
VENDOR_DIR = REPO / "vendor"
OCUDU_SRC = VENDOR_DIR / "ocudu"
OCUDU_O1_ADAPTER_SRC = VENDOR_DIR / "ocudu_o1_adapter"
OCUDU_NETCONF_SRC = VENDOR_DIR / "ocudu_netconf"

#: OCUDU component -> (image repository suffix, Dockerfile target).  CU and
#: CU-UP need neither UHD nor DPDK, so they build against the lean target.
OCUDU_COMPONENTS = {
    "gnb": ("ocudu/ocudu/gnb", "runtime"),
    "cu-cp": ("ocudu/ocudu/cu-cp", "runtime-lean"),
    "cu-up": ("ocudu/ocudu/cu-up", "runtime-lean"),
    "du": ("ocudu/ocudu/du", "runtime"),
}

#: Conservative target for ``ocudu.march: auto`` when the nodes cannot be
#: queried (dry run, or no cluster).  ``ensure_images`` resolves the real one.
FALLBACK_MARCH = "x86-64-v3"

#: Node Feature Discovery label the kubelet advertises for AVX-512.
AVX512_LABEL = "feature.node.kubernetes.io/cpu-cpuid.AVX512F"


@dataclass(frozen=True)
class ImageBuild:
    reference: str
    context: Path
    dockerfile: Path | None = None
    network_host: bool = False
    build_args: tuple[str, ...] = ()
    target: str | None = None

    def build_argv(self) -> tuple[str, ...]:
        argv = ["docker", "build"]
        if self.network_host:
            argv.extend(("--network", "host"))
        for argument in self.build_args:
            argv.extend(("--build-arg", argument))
        if self.target:
            argv.extend(("--target", self.target))
        argv.extend(("--tag", self.reference))
        if self.dockerfile:
            argv.extend(("--file", str(self.dockerfile)))
        argv.append(str(self.context))
        return tuple(argv)


def _ocudu_df_args(march: str) -> tuple[str, ...]:
    """Docker build args shared by every OCUDU component."""
    jobs = os.environ.get("OCUDU_BUILD_JOBS") or str(os.cpu_count() or 4)
    return (
        "OS=ubuntu",
        "OS_VERSION=24.04",
        f"MARCH={march}",
        f"NUM_JOBS={jobs}",
        "STRIP_BIN=1",
    )


def ocudu_image_builds(plan: AddressPlan, march: str) -> tuple[ImageBuild, ...]:
    """OCUDU function + O1 sidecar images, built from the vendored sources."""
    testbed = plan.testbed
    registry = testbed.cluster.registry
    tag = testbed.ocudu.tag

    real = tuple(
        gnb for gnb in testbed.gnbs if gnb.kind.value == "ocudu" and not gnb.simulated
    )
    if not real:
        return ()

    components: set[str] = set()
    if any(not gnb.is_split for gnb in real):
        components.add("gnb")
    if any(gnb.is_split for gnb in real):
        components.update({"cu-cp", "cu-up", "du"})

    dockerfile = OCUDU_SRC / "docker" / "Dockerfile"
    common = _ocudu_df_args(march)
    builds: list[ImageBuild] = [
        ImageBuild(
            reference=f"{registry}/{repository}:{tag}",
            context=OCUDU_SRC,
            dockerfile=dockerfile,
            build_args=(*common, f"COMPONENT={component}"),
            target=target,
        )
        for component, (repository, target) in OCUDU_COMPONENTS.items()
        if component in components
    ]
    builds.extend(
        (
            ImageBuild(
                reference=f"{registry}/ocudu/o1_adapter:{tag}",
                context=OCUDU_O1_ADAPTER_SRC,
            ),
            ImageBuild(
                reference=f"{registry}/ocudu/netconf:{tag}",
                context=OCUDU_NETCONF_SRC,
            ),
        )
    )
    return tuple(builds)


def image_builds(
    plan: AddressPlan, march: str | None = None
) -> tuple[ImageBuild, ...]:
    """Return custom images this scenario can deploy, in deployment order."""
    testbed = plan.testbed
    registry = testbed.cluster.registry
    builds: list[ImageBuild] = []

    if testbed.argo_enabled or tuple(nic.targets(plan)):
        builds.append(
            ImageBuild(
                reference=f"{registry}/{nic.NIC_IMAGE_REPO}:{nic.NIC_IMAGE_TAG}",
                context=OPS_DIR,
                dockerfile=OPS_DIR / "image" / "Dockerfile",
            )
        )

    if testbed.nori.enabled:
        builds.append(
            ImageBuild(
                reference=f"{registry}/{nori.NORI_IMAGE_REPO}:{nori.NORI_IMAGE_TAG}",
                context=NORI_DIR,
            )
        )

    descriptors = xapps.render(plan)
    for name in testbed.xapps:
        builds.append(
            ImageBuild(
                reference=descriptors[name]["image"],
                context=xapps.xapps_root() / XAPP_DIRS[name],
                network_host=True,
            )
        )

    # rApps are built from their repository root (the Dockerfile copies `src/`),
    # and the image name comes from the chart, so the same render that patches
    # the package also names the image that package will pull.
    for entry in rapps.render(plan).values():
        builds.append(
            ImageBuild(
                reference=entry["image"],
                context=Path(entry["source"]),
                network_host=True,
            )
        )

    if testbed.ocudu.build != "never":
        resolved = march or (
            FALLBACK_MARCH
            if testbed.ocudu.march == "auto"
            else testbed.ocudu.march
        )
        builds.extend(ocudu_image_builds(plan, resolved))

    return tuple(builds)


def _ocudu_nodes(plan: AddressPlan) -> set[str]:
    """Every node that will run an OCUDU pod."""
    nodes: set[str] = set()
    for gnb in plan.testbed.gnbs:
        if gnb.kind.value == "ocudu" and not gnb.simulated:
            nodes.update(gnb.split_nodes.values())
    return nodes


def resolve_march(plan: AddressPlan, sh: Runner) -> str:
    """Turn ``ocudu.march: auto`` into a build target from the nodes' NFD labels.

    AVX-512 is the only feature that meaningfully changes the OCUDU build, and
    the nodes advertise it (``feature.node.kubernetes.io/cpu-cpuid.AVX512F``).
    Anything we cannot verify -- a dry run, an unlabelled node, a node that
    does not exist yet -- falls back to the baseline target instead of guessing.
    """
    spec = plan.testbed.ocudu
    if spec.march != "auto":
        return spec.march
    if sh.dry_run:
        return FALLBACK_MARCH

    wanted = _ocudu_nodes(plan)
    if not wanted:
        return FALLBACK_MARCH

    raw = sh.run(
        ["kubectl", "get", "nodes", "-o", "json"],
        check=False,
        capture=True,
        quiet=True,
    )
    if raw is None or raw.returncode != 0 or not raw.stdout.strip():
        return FALLBACK_MARCH
    try:
        items = json.loads(raw.stdout)["items"]
    except (ValueError, KeyError):
        return FALLBACK_MARCH

    labels = {
        item.get("metadata", {}).get("name", ""): item.get("metadata", {}).get(
            "labels", {}
        )
        for item in items
    }
    if not wanted <= set(labels):
        return FALLBACK_MARCH
    if all(labels[name].get(AVX512_LABEL) == "true" for name in wanted):
        return "x86-64-v4"
    return FALLBACK_MARCH


def ensure_images(plan: AddressPlan, sh: Runner) -> None:
    """Ensure every required local image exists remotely, building only misses."""
    march = resolve_march(plan, sh)
    builds = image_builds(plan, march=march)
    if not builds:
        print("No scenario-owned images need publishing.")
        return

    ocudu_references = {
        image.reference for image in ocudu_image_builds(plan, march)
    }
    force = plan.testbed.ocudu.build == "always"

    for image in builds:
        if force and image.reference in ocudu_references:
            print(f"ocudu.build=always, rebuilding: {image.reference}")
            sh.run(image.build_argv(), note=f"rebuild {image.reference}")
            sh.run(("docker", "push", image.reference), note=f"push {image.reference}")
            continue

        present = _manifest_exists(image.reference, sh)
        if present is None:
            # Dry runs cannot query the registry. Show the conditional commands
            # without implying that an image is missing.
            sh.run(
                _manifest_argv(image.reference),
                check=False,
                capture=True,
                note=f"check whether {image.reference} is already in the registry",
            )
            sh.run(
                image.build_argv(),
                note=f"build only if {image.reference} is absent",
            )
            sh.run(
                ("docker", "push", image.reference),
                note=f"push only if {image.reference} is absent",
            )
            continue
        if present:
            print(f"already in registry, skipping: {image.reference}")
            continue

        print(f"not found in registry, building: {image.reference}")
        sh.run(image.build_argv())
        sh.run(("docker", "push", image.reference))


def _manifest_argv(reference: str) -> tuple[str, ...]:
    return ("docker", "manifest", "inspect", "--insecure", reference)


def _manifest_exists(reference: str, sh: Runner) -> bool | None:
    if sh.dry_run:
        return None
    result = sh.run(
        _manifest_argv(reference),
        check=False,
        capture=True,
        quiet=True,
    )
    if result is None:
        return None
    if result.returncode == 0:
        return True

    detail = "\n".join(part for part in (result.stderr, result.stdout) if part).strip()
    lowered = detail.lower()
    if (
        "no such manifest" in lowered
        or "manifest unknown" in lowered
        or "manifest_unknown" in lowered
        or ("404" in lowered and "manifest" in lowered)
    ):
        return False

    raise StepError(
        f"could not check registry image {reference}: "
        f"{detail or 'docker manifest inspect failed'}"
    )
