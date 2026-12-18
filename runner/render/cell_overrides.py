"""Project the scenario's ``ocudu.config.cell_cfg`` overrides onto an O1 datastore.

Both deployment shapes run with ``o1.enable_ocudu_o1: true`` (the chart's
default, and what ``render/split.py`` pins), so the gNB's effective config is
NOT the YAML under ``config:`` -- it is the NRM XML seeded into the netconf
server's datastore, which the O1 adapter then templates back into the gNB's own
YAML.  An override therefore has to be written into that XML, or it is ignored.

The user-facing side stays in OCUDU's own YAML vocabulary -- the scenario says
``cell_cfg.pdsch.max_rank``, the way the OCUDU config file would -- and this
module maps it onto the YANG leaves that carry it.  The mapping table below is
the inverse of the adapter's own projection
(``ran-helm-charts/ocudu-gnb/vendor/ocudu_o1_adapter/src/yaml_to_netconf.py``:
``_CHANNEL_CONTAINERS`` + the base extension group), so a leaf accepted here is
one the adapter knows how to render back out.

Leaves the runner derives from another block of the scenario (``radio.pci``,
``radio.slices``, ...) are refused one level up in ``runner/config.py``: the two
sources would fight, and the runner's own value is applied last.
"""

from __future__ import annotations

import re
from typing import Any, Mapping
from xml.sax.saxutils import escape

from ..errors import RenderError

#: OCUDU ``cell_cfg`` group -> the YANG extension container holding its leaves.
#: Keys are the names OCUDU's YAML uses; the values are the vendor's
#: ``ocudu_nrcelldu_*_extensions`` containers.
_GROUPS: dict[str, str] = {
    "ssb": "ocudu_nrcelldu_ssb_extensions",
    "prach": "ocudu_nrcelldu_prach_extensions",
    # OCUDU renames the YAML key, the YANG container keeps the old name.
    "tdd_ul_dl_cfg": "ocudu_nrcelldu_tdd_extensions",
    "pdsch": "ocudu_nrcelldu_pdsch_extensions",
    "pusch": "ocudu_nrcelldu_pusch_extensions",
    "pucch": "ocudu_nrcelldu_pucch_extensions",
    "pdcch": "ocudu_nrcelldu_pdcch_extensions",
    "csi": "ocudu_nrcelldu_csi_extensions",
    "srs": "ocudu_nrcelldu_srs_extensions",
    "paging": "ocudu_nrcelldu_paging_extensions",
    "drx": "ocudu_nrcelldu_drx_extensions",
    "mac_cell_group": "ocudu_nrcelldu_mac_cell_group_extensions",
    "sib": "ocudu_nrcelldu_sib_extensions",
}

#: The container every cell-level extension hangs off, and its closing tag.
_CELL_EXTENSIONS = "ocudu_nrcelldu_extensions"

#: ``cell_cfg`` leaves that sit in the base container rather than a group of
#: their own.
_BASE_CONTAINER = "ocudu_nrcelldu_base_extensions"
_BASE_LEAVES = frozenset(
    {"nof_antennas_dl", "nof_antennas_ul", "common_scs", "band"}
)


def apply_cell_overrides(
    block: str, overrides: Mapping[str, Any] | None, *, where: str
) -> str:
    """Write ``ocudu.config.cell_cfg`` into one NRM XML block.

    ``overrides`` is the parsed ``ocudu.config`` mapping of one gNB (the whole
    mapping, not just ``cell_cfg``: it is what ``runner/config.py`` keeps).
    Returns the block unchanged when there is nothing to apply.

    Every leaf is written either in place -- replacing the value of an existing
    element -- or as a new element inside its container's, matching the
    indentation the datastore uses, so the rendered XML keeps the chart's
    layout.  A leaf the datastore cannot carry (no container for its group, or
    a value that is not a scalar) is an error: silently dropping it would
    deploy a gNB that does not have the parameter the scenario asked for.
    """
    cell = (overrides or {}).get("cell_cfg") or {}
    if not cell:
        return block

    if f"</{_CELL_EXTENSIONS}>" not in block:
        raise RenderError(
            f"{where}: ocudu.config.cell_cfg was set, but this datastore has no "
            f"<{_CELL_EXTENSIONS}> container (it is not a DU datastore). The "
            f"chart's NRM layout changed - refusing to drop the override."
        )

    for key, value in cell.items():
        container, leaves = _leaves_for(key, value, where)
        block = _write_leaves(block, container, leaves)
    return block


def _leaves_for(
    key: str, value: Any, where: str
) -> tuple[str, dict[str, str]]:
    """Split one ``cell_cfg`` key into (container, {leaf: XML text})."""
    if key in _BASE_LEAVES:
        return _BASE_CONTAINER, {key: _text(key, value, where)}
    group = _GROUPS.get(key)
    if group is None:
        raise RenderError(
            f"{where}: ocudu.config.cell_cfg.{key} cannot be written into the O1 "
            f"datastore (no YANG container carries it). Supported: "
            f"{', '.join(sorted(_BASE_LEAVES | set(_GROUPS)))}. The O1 adapter "
            f"maps only these groups (vendor/ocudu_o1_adapter/src/"
            f"yaml_to_netconf.py: _CHANNEL_CONTAINERS)."
        )
    if not isinstance(value, Mapping):
        raise RenderError(
            f"{where}: ocudu.config.cell_cfg.{key} must be a mapping of OCUDU "
            f"leaves (e.g. {key}: {{max_rank: 4}}), got {type(value).__name__}"
        )
    return group, {
        leaf: _text(leaf, leaf_value, f"{where}: cell_cfg.{key}")
        for leaf, leaf_value in value.items()
    }


def _text(leaf: str, value: Any, where: str) -> str:
    """Render one leaf value the way the YANG expects it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        # `common_scs` is an enum in the model (`KHZ_30`) but an integer in
        # OCUDU's own YAML (_STANDARD_ATTRS' sibling: the SCS is typed there
        # too).  Every other integer leaf is a plain count.
        if leaf == "common_scs":
            return f"KHZ_{value}"
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return escape(value)
    raise RenderError(
        f"{where}.{leaf}: {value!r} is not a scalar; the O1 datastore cannot "
        f"carry lists or nested mappings under a cell_cfg leaf"
    )


def _write_leaves(
    block: str, container: str, leaves: Mapping[str, str]
) -> str:
    """Set every leaf of one container, creating it when the chart has none."""
    match = re.search(
        rf"(<{container}\b[^>]*>)(.*?)(</{container}>)", block, re.DOTALL
    )
    if match is None:
        return _new_container(block, container, leaves)

    inner = match.group(2)
    for leaf, text in leaves.items():
        element = re.compile(
            rf"<{leaf}>[^<]*</{leaf}>|<{leaf}/>"
        )
        if element.search(inner):
            inner = element.sub(
                lambda _m, l=leaf, t=text: f"<{l}>{t}</{l}>", inner, count=1
            )
        else:
            inner = _insert_leaf(inner, leaf, text)
    return block[: match.start(2)] + inner + block[match.end(2) :]


def _insert_leaf(inner: str, leaf: str, text: str) -> str:
    """Add one element to a container, adopting its existing indentation."""
    child = re.search(r"(?m)^([ \t]+)<", inner)
    # `inner` ends with the newline + indent that sits in front of the closing
    # tag; the new element goes ABOVE that, not after it.
    tail_match = re.search(r"\n[ \t]*$", inner)
    tail = tail_match.group(0) if tail_match else ""
    trimmed = inner[: tail_match.start()] if tail_match else inner
    if child is not None:
        indent = child.group(1)
    else:
        indent = tail.rsplit("\n", 1)[-1] + "  "
    return f"{trimmed}\n{indent}<{leaf}>{text}</{leaf}>{tail}"


def _new_container(
    block: str, container: str, leaves: Mapping[str, str]
) -> str:
    """Create a container the chart's datastore does not carry (e.g. pusch).

    The reference datastore carries no ``ocudu_nrcelldu_pusch_extensions`` at
    all, so an override that only sets a PUSCH leaf has to add the container
    too.  Sibling order inside the cell extensions does not matter to sysrepo
    (the datastore is edited as XML), so it is appended last.
    """
    closing = f"</{_CELL_EXTENSIONS}>"
    match = re.search(rf"(?m)^([ \t]*){re.escape(closing)}", block)
    if match is None:  # pragma: no cover - guarded by apply_cell_overrides
        raise RenderError(f"no {closing} in the O1 datastore")
    outer = match.group(1)
    body = "".join(
        f"{outer}    <{leaf}>{text}</{leaf}>\n" for leaf, text in leaves.items()
    )
    addition = (
        f"{outer}  <{container}>\n{body}{outer}  </{container}>\n"
    )
    return block[: match.start()] + addition + block[match.start() :]
