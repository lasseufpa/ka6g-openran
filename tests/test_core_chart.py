"""The open5gs chart must not carry a core's ADDRESS, and must not roll one.

Two properties are pinned here, both learned from a live failure:

* **No address defaults.**  An N2/N3 address belongs to one core.  A chart that
  ships one gives every site -- and every SECOND core in a multi-core scenario --
  the same address, because the wrapper's values are the last `-f` and a key it
  does not override is simply inherited.  The runner renders one block per core
  (`runner/render/core.py`), so the chart's job is to refuse to render without
  one.
* **Recreate, not RollingUpdate, for the NFs that hold a static address.**  A
  static macvlan address cannot be held by two pods at once: `RollingUpdate`
  creates the replacement first, multus fails with
  `failed to set "n2" UP: address already in use`, and the rollout never
  finishes -- every `helm --wait` on the release then hangs until it times out.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
CHART_DIR = REPO / "core-helm-charts" / "open5gs"
CHART_VALUES = CHART_DIR / "open5gs" / "values.yaml"
POST_RENDER = CHART_DIR / "post-render-strategy.py"

#: Enough for the NAD template to render: the four fields it needs per half.
ADDRESS_ARGS = [
    "--set", "multus.amf.master=ens18",
    "--set", "multus.amf.ipAdd=172.21.6.94",
    "--set", "multus.amf.netmask=22",
    "--set", "multus.upf.master=eno1",
    "--set", "multus.upf.ipAdd=172.21.8.95",
    "--set", "multus.upf.netmask=22",
]


def _render(*extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "t", "./open5gs", "-n", "core", *extra],
        cwd=CHART_DIR,
        capture_output=True,
        text=True,
    )


def _strategies(manifest: str) -> dict[str, str]:
    out = {}
    for doc in yaml.safe_load_all(manifest):
        if doc and doc.get("kind") == "Deployment":
            out[doc["metadata"]["name"]] = doc["spec"]["strategy"]["type"]
    return out


def test_chart_ships_no_core_address_defaults() -> None:
    multus = yaml.safe_load(CHART_VALUES.read_text(encoding="utf-8"))["multus"]

    for half in ("amf", "upf"):
        assert multus[half]["master"] == ""
        assert multus[half]["ipAdd"] == ""
        assert multus[half]["netmask"] == ""
        assert multus[half]["mac"] == ""

    # No emulated fabric by default either: `mininet` would imply gateway
    # addresses nobody configured.
    assert multus["mode"] == "direct"
    assert multus["mininetRoutes"] == {"amf": [], "upf": []}


def test_chart_refuses_to_render_without_an_address() -> None:
    result = _render()

    assert result.returncode != 0
    assert "multus.amf.master, multus.amf.ipAdd and multus.amf.netmask" in result.stderr
    # It must not fall back to some other address.
    assert "ipAdd" not in result.stdout


def test_post_renderer_makes_the_static_address_nfs_recreate() -> None:
    manifest = _render(*ADDRESS_ARGS)
    assert manifest.returncode == 0, manifest.stderr

    patched = subprocess.run(
        [sys.executable, str(POST_RENDER)],
        input=manifest.stdout,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    strategies = _strategies(patched)
    # Release name is `t`, so the NFs are `t-amf` / `t-upf`: the match must not
    # depend on the release being called `open5gs`.
    assert strategies["t-amf"] == "Recreate"
    assert strategies["t-upf"] == "Recreate"
    # Everything else keeps rolling: they use the pod network, so no outage.
    assert {name for name, kind in strategies.items() if kind == "Recreate"} == {
        "t-amf",
        "t-upf",
    }

    # `rollingUpdate` is invalid alongside Recreate; the block must be gone.
    amf = next(
        doc
        for doc in yaml.safe_load_all(patched)
        if doc and doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "t-amf"
    )
    assert "rollingUpdate" not in amf["spec"]["strategy"]


def test_post_renderer_is_idempotent() -> None:
    manifest = _render(*ADDRESS_ARGS)
    assert manifest.returncode == 0, manifest.stderr

    once = subprocess.run(
        [sys.executable, str(POST_RENDER)], input=manifest.stdout, capture_output=True, text=True
    ).stdout
    twice = subprocess.run(
        [sys.executable, str(POST_RENDER)], input=once, capture_output=True, text=True
    ).stdout

    assert once == twice


def test_post_renderer_leaves_a_deployment_without_a_multus_interface_alone() -> None:
    document = (
        "kind: Deployment\n"
        "metadata:\n"
        "  name: t-smf\n"
        "spec:\n"
        "  strategy:\n"
        "    type: RollingUpdate\n"
    )

    result = subprocess.run(
        [sys.executable, str(POST_RENDER)],
        input=document,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert result == document


def test_post_renderer_refuses_a_renamed_static_address_nf() -> None:
    """A static-address NF that lost its multus annotation must not pass silently."""
    document = (
        "kind: Deployment\n"
        "metadata:\n"
        "  name: t-amf\n"
        "spec:\n"
        "  strategy:\n"
        "    type: RollingUpdate\n"
    )

    result = subprocess.run(
        [sys.executable, str(POST_RENDER)], input=document, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "t-amf" in result.stderr
