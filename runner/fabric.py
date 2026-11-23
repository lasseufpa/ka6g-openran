"""The emulated fabric: the topology document the scenario is built on.

There is **no built-in fabric**.  ``transport.topology`` names the file the
runner extends, and that file is the only source of:

* the **switches that exist**, because an attachment point must name one of
  them -- otherwise Mininet rejects the whole document and the pod restarts
  forever;
* the **addresses already in use**, because the generated emulated-access
  subnets (``10.0.x.0/24``) must not collide with a gateway the topology already
  defines.

The file may live anywhere in this repository (``topologies/`` is the
conventional place for scenario-specific fabrics) or in the Mininet chart's
``files/`` directory, which ships reusable examples.

Keeping the reading here, with no import of the runner's config or renderer,
lets both of them ask the same questions without a circular import.
"""

from __future__ import annotations

import ipaddress
import json
from functools import lru_cache
from pathlib import Path

from .errors import ConfigError

#: Repository root (the parent of the ``runner`` package).
REPO = Path(__file__).resolve().parents[1]


def search_paths() -> tuple[Path, ...]:
    """Where a topology name is looked for, in order."""
    return (
        REPO / "topologies",
        REPO / "tn-mininet-charts" / "mininet" / "files",
    )


def resolve(name: str) -> Path:
    """Find a topology document by name.

    An absolute path is used as given; anything else is tried as a path relative
    to this repository (``topologies/ka6g-reference.json``), then by name in
    ``topologies/`` and in the Mininet chart's ``files/`` (where the packaged
    examples live).
    """
    candidate = Path(name).expanduser()
    if candidate.is_absolute():
        if candidate.exists():
            return candidate
        raise ConfigError(f"transport.topology: {candidate} does not exist")
    relative = REPO / candidate
    if relative.is_file():
        return relative
    for directory in search_paths():
        path = directory / name
        if path.is_file():
            return path
    offered: list[str] = []
    for directory in search_paths():
        offered += sorted(entry.name for entry in directory.glob("*.json"))
    raise ConfigError(
        f"transport.topology: {name!r} not found. Looked in {REPO} and "
        f"{', '.join(str(d) for d in search_paths())}. Available: "
        f"{', '.join(offered) or 'none'}"
    )


@lru_cache(maxsize=None)
def load(name: str) -> dict:
    """Read and parse one topology document.

    Cached because config validation, the address plan and the topology renderer
    all ask for it; the file does not change while one command runs.
    """
    path = resolve(name)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"transport.topology: {path} is not valid JSON: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("nodes"), dict):
        raise ConfigError(
            f"transport.topology: {path} has no `nodes` mapping; it is not a "
            f"topology document"
        )
    if not isinstance(document.get("metadata"), dict):
        raise ConfigError(
            f"transport.topology: {path} has no `metadata` block; the Mininet "
            f"runtime requires `metadata.name` and `metadata.version`"
        )
    if not isinstance(document.get("links"), list):
        raise ConfigError(
            f"transport.topology: {path} has no `links` list; it is not a "
            f"topology document"
        )
    return document


def switch_names(document: dict) -> tuple[str, ...]:
    """Switches of one topology document, in file order."""
    return tuple(
        name
        for name, node in document.get("nodes", {}).items()
        if isinstance(node, dict) and node.get("type") == "switch"
    )


def usable_switches(topology: str) -> tuple[str, ...]:
    """The switches an attachment point may name.

    A topology without any switch cannot carry an attachment, and saying so here
    beats a Mininet document with a link to a node that does not exist.
    """
    switches = switch_names(load(topology))
    if not switches:
        raise ConfigError(
            f"transport.topology: {topology!r} declares no node of type "
            f"'switch', so nothing can be attached to it"
        )
    return switches


def networks(document: dict) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Every IPv4 subnet the topology already addresses.

    Read from the host blocks (``ip``, ``interfaces[].ip`` and
    ``vlan_subinterfaces[].ip``), which is where the emulated gateways and their
    transport links live.  A generated access subnet that overlaps one of these
    would give two interfaces the same address range on the same node.
    """
    out: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []

    def _add(value: object) -> None:
        if not isinstance(value, str) or "/" not in value:
            return
        try:
            out.append(ipaddress.ip_interface(value).network)
        except ValueError:
            return

    for node in document.get("nodes", {}).values():
        if not isinstance(node, dict) or node.get("type") != "host":
            continue
        ip = node.get("ip")
        for value in ip if isinstance(ip, list) else [ip]:
            _add(value)
        for interface in (node.get("interfaces") or {}).values():
            if isinstance(interface, dict):
                _add(interface.get("ip"))
        for vlan in node.get("vlan_subinterfaces") or []:
            if isinstance(vlan, dict):
                _add(vlan.get("ip"))
    return tuple(out)
