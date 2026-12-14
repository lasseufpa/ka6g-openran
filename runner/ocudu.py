"""OCUDU build inputs: per-component source refs and image naming.

The scenario names a git tag or commit for each image-producing component of
the gNB; it never names an image reference.  The registry comes from
``cluster.registry`` and the repositories are fixed here, because the runner is
the thing that builds and pushes these images from the vendored submodules.

The sidecar components (``o1_adapter`` and ``netconf``) live in their own
upstream repositories and are versioned independently of OCUDU, which is why
each component carries its own source reference rather than sharing one tag.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class OcuduSource:
    """A source revision in one vendored git repository."""

    tag: str | None = None
    commit: str | None = None

    @property
    def ref(self) -> str:
        return self.tag or self.commit or ""

    @property
    def kind(self) -> str:
        return "tag" if self.tag else "commit"


@dataclass(frozen=True)
class OcuduComponent:
    """How one OCUDU/sidecar image is built and published."""

    key: str
    repository: str
    #: Dockerfile target inside the OCUDU repo, or ``None``.
    target: str | None
    source_repo: str
    #: Dockerfile path relative to the source checkout, or ``None`` when the
    #: repository's root Dockerfile applies.
    dockerfile: str | None = None
    #: Whether the OCUDU CPU instruction-set build arg applies.
    march: bool = False
    #: Value of the OCUDU Dockerfile's ``COMPONENT`` build arg (None for the
    #: sidecar repos, whose Dockerfiles do not take it).
    build_component: str | None = None


OCUDU_COMPONENTS: dict[str, OcuduComponent] = {
    "gnb": OcuduComponent(
        "gnb", "ocudu/ocudu/gnb", "runtime", "ocudu", "docker/Dockerfile", True, "gnb"
    ),
    "cu_cp": OcuduComponent(
        "cu_cp", "ocudu/ocudu/cu-cp", "runtime-lean", "ocudu", "docker/Dockerfile", True, "cu-cp"
    ),
    "cu_up": OcuduComponent(
        "cu_up", "ocudu/ocudu/cu-up", "runtime-lean", "ocudu", "docker/Dockerfile", True, "cu-up"
    ),
    "du": OcuduComponent(
        "du", "ocudu/ocudu/du", "runtime", "ocudu", "docker/Dockerfile", True, "du"
    ),
    "o1_adapter": OcuduComponent(
        "o1_adapter", "ocudu/o1_adapter", None, "ocudu_o1_adapter"
    ),
    "netconf": OcuduComponent(
        "netconf", "ocudu/netconf", None, "ocudu_netconf"
    ),
}

#: Sidecars deployed with every OCUDU gNB.
SIDECAR_COMPONENTS: tuple[str, ...] = ("o1_adapter", "netconf")

#: Image-producing functions by CU/DU split shape.
FUNCTION_COMPONENTS: dict[str, tuple[str, ...]] = {
    "monolithic": ("gnb",),
    "cu-du": ("cu_cp", "cu_up", "du"),
}


def required_components(split: str) -> tuple[str, ...]:
    """The source keys a gNB of this split must declare."""
    try:
        functions = FUNCTION_COMPONENTS[split]
    except KeyError:  # pragma: no cover - guarded by config parsing
        raise ValueError(f"unknown OCUDU split {split!r}") from None
    return functions + SIDECAR_COMPONENTS


def image_tag_for(source: OcuduSource) -> str:
    """The Docker tag derived from a source reference.

    Tag and commit names are used as given.  A git tag may contain characters
    that Docker does not allow in an image tag (``/`` is the common one), so
    those are folded to ``-``; the original value is recorded in the image
    labels when the runner builds it.
    """
    raw = source.ref
    tag = re.sub(r"[^A-Za-z0-9_.-]", "-", raw)
    if not tag or not re.match(r"^[A-Za-z0-9_]", tag):
        tag = "_" + tag
    return tag[:128]


def image_reference(registry: str, component: str, source: OcuduSource) -> str:
    """The full registry reference for one component and source revision."""
    spec = OCUDU_COMPONENTS[component]
    return f"{registry}/{spec.repository}:{image_tag_for(source)}"
