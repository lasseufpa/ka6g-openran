"""Build and publish scenario-owned images that are absent from the registry."""

from __future__ import annotations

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


@dataclass(frozen=True)
class ImageBuild:
    reference: str
    context: Path
    dockerfile: Path | None = None
    network_host: bool = False

    def build_argv(self) -> tuple[str, ...]:
        argv = ["docker", "build"]
        if self.network_host:
            argv.extend(("--network", "host"))
        argv.extend(("--tag", self.reference))
        if self.dockerfile:
            argv.extend(("--file", str(self.dockerfile)))
        argv.append(str(self.context))
        return tuple(argv)


def image_builds(plan: AddressPlan) -> tuple[ImageBuild, ...]:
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

    return tuple(builds)


def ensure_images(plan: AddressPlan, sh: Runner) -> None:
    """Ensure every required local image exists remotely, building only misses."""
    builds = image_builds(plan)
    if not builds:
        print("No scenario-owned images need publishing.")
        return

    for image in builds:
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
