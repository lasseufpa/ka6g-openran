"""xApp onboarding descriptors, patched from the config.

The xApps are singletons: one KPM and one CCC subscribe to **every** connected
E2 node, so adding radios needs no new xApp.  What must change per site is only

* the image registry, and
* the InfluxDB endpoint (resolved from the cluster, see
  :mod:`runner.observability`).

The descriptors are *patched*, never rewritten: ``init/config-file.json`` stays
the reference for the subscription metrics, RAN function ids and schema.

Node discovery
--------------

``hwxapp.py`` iterates every CONNECTED E2 node from the SDL and, when
``controls.subscription.e2NodeList`` is empty, subscribes to all of them.  With
more than one radio the per-node list would silently *exclude* the others, so
the runner empties it.  The same rule applies to ``controls.ccc_slicing.targets``
(empty = every connected E2 node).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..addressing import AddressPlan
from ..errors import RenderError

#: xApp name -> directory under ``xapps/``.
XAPP_DIRS: dict[str, str] = {
    "kpm": "kpm-python-xapp",
    "ccc": "ccc-python-x-app",
}


@dataclass(frozen=True)
class Descriptor:
    xapp: str
    namespace: str
    name: str
    version: str
    image: str
    document: dict[str, Any]


def xapps_root() -> Path:
    return Path(__file__).resolve().parents[2] / "xapps"


def render(plan: AddressPlan, influx: Any = None) -> dict[str, Any]:
    """Return ``{xapp: {descriptor fields}}`` for every enabled xApp."""
    multiple_radios = len(plan.pairs) > 1
    out: dict[str, Any] = {}

    for name in plan.testbed.xapps:
        directory = XAPP_DIRS.get(name)
        if directory is None:  # pragma: no cover - guarded by config validation
            raise RenderError(f"unknown xApp {name!r}")
        path = xapps_root() / directory / "init" / "config-file.json"
        if not path.exists():  # pragma: no cover - repo layout guard
            raise RenderError(f"{path}: xApp descriptor not found")
        document = json.loads(path.read_text(encoding="utf-8"))

        _set_registry(document, plan.testbed.cluster.registry)
        if influx is not None:
            _set_appenv(document, influx.as_env())
        if multiple_radios:
            _subscribe_to_all_nodes(document, where=f"{name} descriptor")

        out[name] = {
            "namespace": "ricxapp",
            "name": document.get("name", name),
            "version": document.get("version", "1.0.0"),
            "image": _image_ref(document),
            "document": document,
        }
    return out


def _set_registry(document: dict[str, Any], registry: str) -> None:
    changed = 0
    for container in document.get("containers") or []:
        image = container.get("image")
        if isinstance(image, dict) and "registry" in image:
            image["registry"] = registry
            changed += 1
    # Some descriptors keep a top-level registry as well.
    if "registry" in document:
        document["registry"] = registry
        changed += 1
    if changed == 0:
        raise RenderError(
            "xApp descriptor has no `containers[].image.registry` to patch; "
            "the descriptor layout changed"
        )


def _set_appenv(document: dict[str, Any], env: dict[str, str]) -> None:
    appenv = document.setdefault("appenv", {})
    if not isinstance(appenv, dict):  # pragma: no cover - defensive
        raise RenderError("xApp descriptor `appenv` is not an object")
    appenv.update(env)


def _subscribe_to_all_nodes(document: dict[str, Any], *, where: str) -> None:
    controls = document.get("controls")
    if not isinstance(controls, dict):
        return
    subscription = controls.get("subscription")
    if isinstance(subscription, dict) and subscription.get("e2NodeList"):
        subscription["e2NodeList"] = []
    ccc = controls.get("ccc_slicing")
    if isinstance(ccc, dict) and ccc.get("targets"):
        ccc["targets"] = []


def _image_ref(document: dict[str, Any]) -> str:
    for container in document.get("containers") or []:
        image = container.get("image")
        if isinstance(image, dict):
            return f"{image.get('registry')}/{image.get('name')}:{image.get('tag')}"
    return "?"
