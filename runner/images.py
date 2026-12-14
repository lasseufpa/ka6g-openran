"""Build and publish scenario-owned images that are absent from the registry."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping

from .addressing import AddressPlan
from .errors import StepError
from .ocudu import (
    OCUDU_COMPONENTS,
    OcuduSource,
    image_reference,
    required_components,
)
from .render import nic, nori, rapps, xapps
from .sh import Runner

REPO = Path(__file__).resolve().parents[1]
OPS_DIR = REPO / "ops"
NORI_DIR = REPO / "ran-helm-charts" / "nori" / "nori"
XAPP_DIRS = {
    "kpm": "kpm-python-xapp",
    "ccc": "ccc-python-x-app",
}

#: OCUDU sources, kept as submodules under the gNB chart repository.
VENDOR_DIR = REPO / "ran-helm-charts" / "ocudu-gnb" / "vendor"
OCUDU_SRC = VENDOR_DIR / "ocudu"
OCUDU_O1_ADAPTER_SRC = VENDOR_DIR / "ocudu_o1_adapter"
OCUDU_NETCONF_SRC = VENDOR_DIR / "ocudu_netconf"

#: Conservative target for ``gnbs[].ocudu.march: auto`` when the nodes cannot
#: be queried (dry run, or no cluster).  ``resolve_march`` resolves the real one.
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
    #: For OCUDU images: the vendored git repository and the configured source
    #: revision.  ``context`` is the repository checkout (used for display and
    #: dry-run); a real build checks the revision out into a temporary worktree.
    source_repo: Path | None = None
    source_ref: str | None = None
    source_kind: str | None = None
    labels: tuple[tuple[str, str], ...] = ()
    force: bool = False

    def build_argv(self) -> tuple[str, ...]:
        argv = ["docker", "build"]
        if self.network_host:
            argv.extend(("--network", "host"))
        for argument in self.build_args:
            argv.extend(("--build-arg", argument))
        if self.target:
            argv.extend(("--target", self.target))
        for key, value in self.labels:
            argv.extend(("--label", f"{key}={value}"))
        argv.extend(("--tag", self.reference))
        if self.dockerfile:
            dockerfile = self.dockerfile
            if not dockerfile.is_absolute():
                dockerfile = self.context / dockerfile
            argv.extend(("--file", str(dockerfile)))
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


def _march_for(gnb: Any, march: Mapping[str, str] | str | None) -> str:
    """The compiler target for one gNB's OCUDU build."""
    if isinstance(march, Mapping):
        chosen = march.get(gnb.id)
        if chosen:
            return chosen
    elif isinstance(march, str) and march and march != "auto":
        return march
    if gnb.ocudu is not None and gnb.ocudu.march != "auto":
        return gnb.ocudu.march
    return FALLBACK_MARCH


def ocudu_image_builds(
    plan: AddressPlan,
    march: Mapping[str, str] | str | None = None,
) -> tuple[ImageBuild, ...]:
    """OCUDU function + O1 sidecar images, from per-gNB source revisions."""
    testbed = plan.testbed
    registry = testbed.cluster.registry
    real = [
        gnb
        for gnb in testbed.gnbs
        if gnb.kind.value == "ocudu" and not gnb.simulated
    ]
    if not real:
        return ()

    entries: dict[str, dict[str, Any]] = {}
    for gnb in real:
        if gnb.ocudu is None:  # pragma: no cover - guarded by config parsing
            continue
        for role in required_components(gnb.split.value):
            component = OCUDU_COMPONENTS[role]
            source = gnb.ocudu.sources[role]
            reference = image_reference(registry, role, source)
            target_march = _march_for(gnb, march) if component.march else None
            current = entries.get(reference)
            if current is None:
                entries[reference] = {
                    "role": role,
                    "source": source,
                    "march": target_march,
                    "policies": {gnb.ocudu.build},
                }
                continue
            if current["role"] != role or current["source"] != source:
                raise StepError(
                    f"OCUDU image {reference} is requested from two different "
                    f"source revisions ({current['source'].ref!r} and {source.ref!r})"
                )
            if current["march"] != target_march:
                raise StepError(
                    f"OCUDU image {reference} is requested with conflicting "
                    f"march values ({current['march']!r} and {target_march!r})"
                )
            current["policies"].add(gnb.ocudu.build)

    builds: list[ImageBuild] = []
    for reference, entry in entries.items():
        policies: set[str] = entry["policies"]
        if policies == {"never"}:
            continue
        role = entry["role"]
        component = OCUDU_COMPONENTS[role]
        source: OcuduSource = entry["source"]
        repo = VENDOR_DIR / component.source_repo
        args: tuple[str, ...] = ()
        if component.march:
            args = _ocudu_df_args(entry["march"])
        if component.build_component:
            args = (*args, f"COMPONENT={component.build_component}")
        labels: tuple[tuple[str, str], ...] = (
            ("org.ocudu.component", role),
            ("org.ocudu.source.kind", source.kind),
            ("org.ocudu.source.ref", source.ref),
        )
        if component.march:
            labels += (("org.ocudu.march", entry["march"]),)
        builds.append(
            ImageBuild(
                reference=reference,
                context=repo,
                dockerfile=Path(component.dockerfile)
                if component.dockerfile
                else None,
                build_args=args,
                target=component.target,
                source_repo=repo,
                source_ref=source.ref,
                source_kind=source.kind,
                labels=labels,
                force="always" in policies,
            )
        )
    return tuple(builds)


def image_builds(
    plan: AddressPlan,
    march: Mapping[str, str] | str | None = None,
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

    builds.extend(ocudu_image_builds(plan, march))

    return tuple(builds)


def _ocudu_nodes(gnb: Any) -> set[str]:
    """Every node that will run a pod of this OCUDU gNB."""
    return set(gnb.split_nodes.values())


def resolve_march(plan: AddressPlan, sh: Runner) -> dict[str, str]:
    """Resolve each OCUDU gNB's ``march: auto`` from the nodes' NFD labels.

    AVX-512 is the only feature that meaningfully changes the OCUDU build, and
    the nodes advertise it (``feature.node.kubernetes.io/cpu-cpuid.AVX512F``).
    Anything we cannot verify -- a dry run, an unlabelled node, a node that
    does not exist yet -- falls back to the baseline target instead of guessing.
    """
    result: dict[str, str] = {}
    auto_nodes: dict[str, set[str]] = {}
    for gnb in plan.testbed.gnbs:
        if gnb.kind.value != "ocudu" or gnb.simulated or gnb.ocudu is None:
            continue
        if gnb.ocudu.march != "auto":
            result[gnb.id] = gnb.ocudu.march
        else:
            auto_nodes[gnb.id] = _ocudu_nodes(gnb)
    if not auto_nodes:
        return result
    if sh.dry_run:
        result.update({gnb_id: FALLBACK_MARCH for gnb_id in auto_nodes})
        return result

    raw = sh.run(
        ["kubectl", "get", "nodes", "-o", "json"],
        check=False,
        capture=True,
        quiet=True,
    )
    labels: dict[str, Mapping[str, Any]] = {}
    if raw is not None and raw.returncode == 0 and (raw.stdout or "").strip():
        try:
            items = json.loads(raw.stdout)["items"]
        except (ValueError, KeyError):
            items = []
        labels = {
            item.get("metadata", {}).get("name", ""): item.get("metadata", {}).get(
                "labels", {}
            )
            for item in items
        }
    for gnb_id, nodes in auto_nodes.items():
        if (
            nodes
            and nodes <= set(labels)
            and all(labels[name].get(AVX512_LABEL) == "true" for name in nodes)
        ):
            result[gnb_id] = "x86-64-v4"
        else:
            result[gnb_id] = FALLBACK_MARCH
    return result


def _resolve_source_commit(image: ImageBuild, sh: Runner) -> str:
    """Verify the configured tag/commit exists in the vendored source repo."""
    if image.source_repo is None or image.source_ref is None or image.source_kind is None:
        raise StepError(f"{image.reference}: no OCUDU source revision attached")
    if not image.source_repo.exists():
        raise StepError(
            f"OCUDU source repository not found: {image.source_repo} "
            "(run `git submodule update --init --recursive`)"
        )
    revision = (
        f"refs/tags/{image.source_ref}^{{commit}}"
        if image.source_kind == "tag"
        else f"{image.source_ref}^{{commit}}"
    )
    result = sh.run(
        (
            "git",
            "-C",
            str(image.source_repo),
            "rev-parse",
            "--verify",
            "--quiet",
            revision,
        ),
        check=False,
        capture=True,
        quiet=True,
    )
    if result is None or result.returncode != 0 or not (result.stdout or "").strip():
        tags = sh.run(
            ("git", "-C", str(image.source_repo), "tag", "--list"),
            check=False,
            capture=True,
            quiet=True,
        )
        available = (tags.stdout or "").strip() if tags is not None else ""
        suffix = f"; tags present: {available}" if available else ""
        raise StepError(
            f"OCUDU {image.source_kind} {image.source_ref!r} not found in "
            f"{image.source_repo}{suffix}"
        )
    return result.stdout.strip()


def _source_context(
    image: ImageBuild,
    commit: str,
    sh: Runner,
    contexts: dict[tuple[str, str], Path],
    temporaries: list[tuple[Path, Path, Path]],
) -> Path:
    """A temporary worktree checked out at the selected commit."""
    if image.source_repo is None:  # pragma: no cover - guarded by caller
        raise StepError(f"{image.reference}: no OCUDU source repository")
    key = (str(image.source_repo), commit)
    if key in contexts:
        return contexts[key]
    holding = Path(tempfile.mkdtemp(prefix="ka6g-ocudu-src-"))
    tree = holding / "tree"
    sh.run(
        (
            "git",
            "-C",
            str(image.source_repo),
            "worktree",
            "add",
            "--detach",
            str(tree),
            commit,
        ),
        note=f"checkout {image.source_ref} ({commit[:12]}) for {image.reference}",
    )
    contexts[key] = tree
    temporaries.append((image.source_repo, holding, tree))
    return tree


def _cleanup_worktrees(
    temporaries: list[tuple[Path, Path, Path]], sh: Runner
) -> None:
    for repo, holding, tree in temporaries:
        if not sh.dry_run:
            sh.run(
                ("git", "-C", str(repo), "worktree", "remove", "--force", str(tree)),
                check=False,
                capture=True,
                quiet=True,
            )
        shutil.rmtree(holding, ignore_errors=True)


def _build_and_push(
    image: ImageBuild,
    sh: Runner,
    contexts: dict[tuple[str, str], Path],
    temporaries: list[tuple[Path, Path, Path]],
) -> None:
    resolved = image
    if image.source_repo is not None and not sh.dry_run:
        commit = _resolve_source_commit(image, sh)
        tree = _source_context(image, commit, sh, contexts, temporaries)
        resolved = replace(
            image,
            context=tree,
            labels=(*image.labels, ("org.opencontainers.image.revision", commit)),
        )
    note = None
    if image.source_ref:
        note = f"build {image.reference} from {image.source_kind} {image.source_ref}"
    sh.run(resolved.build_argv(), note=note)
    sh.run(("docker", "push", resolved.reference), note=f"push {resolved.reference}")


def ensure_images(plan: AddressPlan, sh: Runner) -> None:
    """Ensure every required local image exists remotely, building only misses."""
    march = resolve_march(plan, sh)
    builds = image_builds(plan, march=march)
    if not builds:
        print("No scenario-owned images need publishing.")
        return

    contexts: dict[tuple[str, str], Path] = {}
    temporaries: list[tuple[Path, Path, Path]] = []
    try:
        for image in builds:
            if image.force:
                print(f"rebuilding: {image.reference}")
                _build_and_push(image, sh, contexts, temporaries)
                continue

            present = _manifest_exists(image.reference, sh)
            if present is None:
                # Dry runs cannot query the registry. Show the conditional
                # commands without implying that an image is missing.
                sh.run(
                    _manifest_argv(image.reference),
                    check=False,
                    capture=True,
                    note=f"check whether {image.reference} is already in the registry",
                )
                _build_and_push(image, sh, contexts, temporaries)
                continue
            if present:
                print(f"already in registry, skipping: {image.reference}")
                continue

            print(f"not found in registry, building: {image.reference}")
            _build_and_push(image, sh, contexts, temporaries)
    finally:
        _cleanup_worktrees(temporaries, sh)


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
