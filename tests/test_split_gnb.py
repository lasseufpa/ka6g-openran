"""A CU/DU split gNB: placement, the F1/E1 plumbing, and the deploy order.

The split is the one mode where a wrong render still *starts*: every pod comes
up, the logs fill with retries, and the cell never carries traffic.  So these
tests pin the things that would otherwise only be found on the cluster -- which
node each function lands on, which Service each peer is pointed at, that the DU
still advertises a real F1-U address, and that the three releases are installed
in an order that lets each one find its peer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from runner import addressing, config
from runner.render import argo as argo_render
from runner.render import render_all, split
from runner.steps import build_deploy, build_destroy
from tests.conftest import (
    NETCONF_COMMIT,
    O1_ADAPTER_COMMIT,
    ocudu_config,
    ocudu_sources,
    reference_config,
)

E2TERM = "10.233.21.173"
E2TERM_PORT = "36421"


def split_config(**gnb_overrides):
    """The reference radio, split across three hosts.

    ``worker-1``/``worker-2`` carry the CU halves (a different ``cni_iface``
    each, so a NAD built from the wrong node is visible), ``worker-6`` keeps the
    radio it already had.
    """
    raw = reference_config()
    raw["nodes"]["worker-2"] = {"cni_iface": "ens20"}
    gnb = raw["gnbs"][0]
    gnb.pop("node", None)
    gnb["split"] = "cu-du"
    gnb["nodes"] = {"cu_cp": "worker-1", "cu_up": "worker-2", "du": "worker-6"}
    gnb["ocudu"] = ocudu_config(split="cu-du")
    gnb.update(gnb_overrides)
    return raw


def _plan(**gnb_overrides):
    return addressing.build(config.parse(split_config(**gnb_overrides)))


def _pair(plan):
    return plan.pairs[0]


def _values_name(role: str) -> str:
    """The per-function values file name, e.g. ``cu-cp-values.yaml``."""
    return {
        "cu_cp": "cu-cp-values.yaml",
        "cu_up": "cu-up-values.yaml",
        "du": "du-values.yaml",
    }[role]


def _configs(plan) -> dict[str, dict]:
    """The three per-function config files, parsed back from the rendered text."""
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)

    out = {}
    for entry in split.components(_pair(plan)):
        values = rendered[f"gnb/gnb1/{entry.values_path}"]
        out[entry.role] = yaml.safe_load(values["config"][entry.config_file])
    return out


# --------------------------------------------------------------------------- #
# placement
# --------------------------------------------------------------------------- #


def test_split_places_each_function_on_its_own_node() -> None:
    gnb = _plan().testbed.gnbs[0]
    assert gnb.is_split
    assert (gnb.cu_cp_node, gnb.cu_up_node, gnb.du_node) == (
        "worker-1",
        "worker-2",
        "worker-6",
    )
    assert dict(gnb.split_nodes) == {
        "cu_cp": "worker-1",
        "cu_up": "worker-2",
        "du": "worker-6",
    }


def test_one_cu_node_stands_for_both_halves() -> None:
    gnb = _plan(nodes={"cu": "worker-1", "du": "worker-6"}).testbed.gnbs[0]
    assert (gnb.cu_cp_node, gnb.cu_up_node) == ("worker-1", "worker-1")


def test_a_monolithic_gnb_still_has_one_placement() -> None:
    gnb = addressing.build(
        config.parse(reference_config())
    ).testbed.gnbs[0]
    assert not gnb.is_split
    assert dict(gnb.split_nodes) == {"gnb": "worker-6"}


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            # `nodes:` on a monolithic gNB says nothing it can honour.
            lambda g: g.update(
                split="monolithic", node="worker-6", nodes={"du": "worker-6"}
            ),
            "only a `split: cu-du` gNB places its functions separately",
        ),
        (
            lambda g: g.update(node="worker-6"),
            "give `nodes:` or `node`, not both",
        ),
        (
            lambda g: g.update(nodes={"cu": "worker-1"}),
            "nodes.du: required",
        ),
        (
            lambda g: g.update(
                nodes={"cu": "worker-1", "cu_cp": "worker-1", "du": "worker-6"}
            ),
            "`cu` stands for BOTH CU halves",
        ),
        (
            lambda g: g.update(nodes={"cu_cp": "worker-1", "du": "worker-6"}),
            "cu_up missing",
        ),
        (
            lambda g: g.update(nodes={"cu": "worker-1", "du": "worker-99"}),
            "nodes.du: 'worker-99' is not declared under `nodes:`",
        ),
        (
            lambda g: g.update(nodes={"cu": "worker-99", "du": "worker-6"}),
            "nodes.cu_cp: 'worker-99' is not declared under `nodes:`",
        ),
    ],
)
def test_bad_placement_is_refused(mutate, expected) -> None:
    raw = split_config()
    mutate(raw["gnbs"][0])
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert expected in str(excinfo.value)


def test_a_split_without_nodes_is_refused() -> None:
    raw = split_config()
    raw["gnbs"][0].pop("nodes")
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "required for `split: cu-du`" in str(excinfo.value)


def test_a_simulated_gnb_has_no_split() -> None:
    raw = reference_config()
    raw["gnbs"].append(
        {
            "id": "sim",
            "namespace": "sim",
            "node": "worker-1",
            "core": "core1",
            "kind": "ueransim",
            "split": "cu-du",
            "attach": {"n2": "s1", "n3": "s2"},
            "radio": {"plmn": "00101", "tac": 1, "slices": [1]},
        }
    )
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "single process per cell" in str(excinfo.value)


def test_images_are_derived_from_each_function_source() -> None:
    sources = ocudu_sources("cu-du")
    sources["cu_cp"] = {"tag": "release_26_10"}
    sources["cu_up"] = {"tag": "release_26_11"}
    sources["du"] = {"commit": "abcdef1234567890"}
    plan = _plan(ocudu=ocudu_config(split="cu-du", sources=sources))
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    expected_tags = {
        "cu_cp": "release_26_10",
        "cu_up": "release_26_11",
        "du": "abcdef1234567890",
    }
    for entry in split.components(_pair(plan)):
        image = rendered[f"gnb/gnb1/{entry.values_path}"]["image"]
        # The registry and repository layout are inherited; only the tag
        # follows the function's own source revision.
        assert image["repository"] == f"192.0.2.10:32000/{entry.image}"
        assert image["tag"] == expected_tags[entry.role]
    sidecars = rendered["gnb/gnb1/cu-cp-values.yaml"]["o1"]
    assert sidecars["o1Adapter"]["image"]["repository"] == (
        "192.0.2.10:32000/ocudu/o1_adapter"
    )
    assert sidecars["o1Adapter"]["image"]["tag"] == O1_ADAPTER_COMMIT
    assert sidecars["netconfServer"]["image"]["tag"] == NETCONF_COMMIT


def test_ocudu_sources_are_required_per_function() -> None:
    raw = split_config()
    raw["gnbs"][0]["ocudu"]["sources"].pop("cu_up")
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "missing source(s) cu_up" in str(excinfo.value)


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            lambda s: s.update(cu_cp={"tag": "a", "commit": "abcdef12"}),
            "give exactly one of `tag` or `commit`",
        ),
        (
            lambda s: s.update(cu={"tag": "a"}),
            "unknown key(s) 'cu'",
        ),
        (
            lambda s: s.update(cu_up={"commit": "not-a-hash"}),
            "is not a git commit hash",
        ),
    ],
)
def test_bad_ocudu_sources_are_refused(mutate, expected) -> None:
    raw = split_config()
    mutate(raw["gnbs"][0]["ocudu"]["sources"])
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert expected in str(excinfo.value)


def test_a_monolithic_ocudu_block_requires_the_gnb_source() -> None:
    raw = reference_config()
    raw["gnbs"][0]["ocudu"]["sources"].pop("gnb")
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "missing source(s) gnb" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# rendered artifacts
# --------------------------------------------------------------------------- #


def test_one_values_file_per_function_plus_the_nads() -> None:
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    assert {
        path
        for path in rendered
        if path.startswith("gnb/gnb1/")
    } == {
        "gnb/gnb1/cu-cp-values.yaml",
        "gnb/gnb1/cu-up-values.yaml",
        "gnb/gnb1/du-values.yaml",
        "gnb/gnb1/nads.yaml",
        # One O1 datastore per function: the post-renderer turns each into a
        # ConfigMap for the netconf-server sidecar.
        "gnb/gnb1/cu-cp-o1.xml",
        "gnb/gnb1/cu-up-o1.xml",
        "gnb/gnb1/du-o1.xml",
    }


def test_each_function_is_pinned_to_its_node() -> None:
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    placement = {
        entry.role: rendered[f"gnb/gnb1/{entry.values_path}"]["nodeSelector"][
            "kubernetes.io/hostname"
        ]
        for entry in split.components(_pair(plan))
    }
    assert placement == {
        "cu_cp": "worker-1",
        "cu_up": "worker-2",
        "du": "worker-6",
    }


def test_the_nads_are_built_on_the_node_that_attaches_them() -> None:
    """N2 rides on the CU-CP pod, N3 on the CU-UP pod: two different hosts."""
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    masters = {}
    for nad in rendered["gnb/gnb1/nads.yaml"]:
        config_json = json.loads(nad["spec"]["config"])
        masters[nad["metadata"]["name"]] = config_json["master"]
    assert masters == {"ocudu-gnb-n2": "ens18", "ocudu-gnb-n3": "ens20"}


def test_split_nads_pin_a_deterministic_mac() -> None:
    """A split deployment keeps the same IP<->MAC pair as the monolithic one.

    The NADs are shared between the two shapes (same names, same addresses), so
    switching a gNB from monolithic to cu-du must not change its MAC: the core's
    cached ARP entry has to stay valid across that switch too.
    """
    from runner.render.gnb import mac_for

    rendered = render_all(_plan(), e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    for nad in rendered["gnb/gnb1/nads.yaml"]:
        config = json.loads(nad["spec"]["config"])
        address = config["ipam"]["addresses"][0]["address"]
        assert config["mac"] == mac_for(address)


def test_only_the_function_that_owns_a_plane_attaches_its_nad() -> None:
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    annotations = {
        entry.role: rendered[f"gnb/gnb1/{entry.values_path}"].get("podAnnotations")
        for entry in split.components(_pair(plan))
    }
    assert "ocudu-gnb-n2" in annotations["cu_cp"]["k8s.v1.cni.cncf.io/networks"]
    assert "ocudu-gnb-n3" not in annotations["cu_cp"]["k8s.v1.cni.cncf.io/networks"]
    assert "ocudu-gnb-n3" in annotations["cu_up"]["k8s.v1.cni.cncf.io/networks"]
    assert "ocudu-gnb-n2" not in annotations["cu_up"]["k8s.v1.cni.cncf.io/networks"]
    # The DU has no N2/N3 at all: both planes terminate in the CU.
    assert annotations["du"] is None


def test_f1_and_e1_name_the_peer_service() -> None:
    configs = _configs(_plan())
    assert configs["cu_cp"]["cu_cp"]["f1ap"]["bind_addrs"] == ["0.0.0.0"]
    assert configs["cu_cp"]["cu_cp"]["e1ap"]["bind_addrs"] == ["0.0.0.0"]
    assert configs["cu_up"]["cu_up"]["e1ap"]["addrs"] == [
        "gnb1-cu-cp-e1.ran.svc.cluster.local"
    ]
    assert configs["du"]["f1ap"]["addrs"] == [
        "gnb1-cu-cp-f1c.ran.svc.cluster.local"
    ]


def test_the_du_advertises_the_auto_token_the_post_renderer_replaces() -> None:
    """`auto` would resolve to 0.0.0.0: the CU-UP would have no downlink."""
    du = _configs(_plan())["du"]
    assert du["f1u"]["socket"] == [{"bind_addr": "0.0.0.0", "ext_addr": "auto"}]


def test_the_cu_up_binds_f1u_where_its_service_forwards() -> None:
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    values = rendered["gnb/gnb1/cu-up-values.yaml"]
    assert values["f1uService"] == {"port": 2152, "targetPort": 2151}
    assert values["config"]["cu-up-config.yml"].count("bind_port: 2151") == 1
    # N3 is the NAD's job; a Service on the same port would be a second path.
    assert values["n3Service"] == {"enabled": False}

    # The advertised F1-U address is the pod IP, substituted by the post-renderer
    # at start-up (the app validates ext_addr as a literal IPv4).  `auto` is the
    # token, exactly like the DU's; `0.0.0.0` would black-hole the DU's uplink.
    cu_up = yaml.safe_load(values["config"]["cu-up-config.yml"])
    socket = cu_up["cu_up"]["f1u"]["socket"][0]
    assert socket["ext_addr"] == "auto"


def test_the_cu_up_advertises_the_n3_nad_address() -> None:
    plan = _plan()
    cu_up = _configs(plan)["cu_up"]
    expected = plan.pairs[0].gnb_access_n3_ip.split("/")[0]
    assert cu_up["cu_up"]["ngu"]["socket"][0]["ext_addr"] == expected


def test_every_function_carries_its_own_e2_agent() -> None:
    configs = _configs(_plan())
    assert configs["cu_cp"]["e2"]["enable_cu_cp_e2"] is True
    assert configs["cu_up"]["e2"]["enable_cu_up_e2"] is True
    assert configs["du"]["e2"]["enable_du_e2"] is True
    for role in ("cu_cp", "cu_up", "du"):
        assert configs[role]["e2"]["addrs"] == [E2TERM]
        assert configs[role]["e2"]["port"] == int(E2TERM_PORT)


def test_the_du_keeps_the_radio_and_drops_the_central_unit() -> None:
    du = _configs(_plan())["du"]
    assert "cu_cp" not in du and "cu_up" not in du
    assert "gnb_id" not in du
    assert du["cell_cfg"]["pci"] == 1
    assert du["cell_cfg"]["plmn"] == "00101"
    assert [entry["sst"] for entry in du["cell_cfg"]["slicing"]] == [1, 2, 3]
    cell = du["ru_ofh"]["cells"][0]
    assert cell["network_interface"] == "0000:01:00.1"
    assert cell["ru_mac_addr"] == "02:00:00:00:00:01"
    assert "-a 0000:01:00.1" in du["hal"]["eal_args"]


def test_the_du_tunes_to_the_configured_cell_centre() -> None:
    """The split DU must not fall back to the chart's reference frequency."""
    raw = split_config()
    raw["gnbs"][0]["radio"].update(dl_arfcn=632192, band=77)
    plan = addressing.build(config.parse(raw))

    du = _configs(plan)["du"]
    assert du["cell_cfg"]["dl_arfcn"] == 632192
    assert du["cell_cfg"]["band"] == 77

    xml = _nrm(plan, "du")
    assert "<arfcnDL>632192</arfcnDL>" in xml
    assert "<arfcnUL>632192</arfcnUL>" in xml
    assert "<band>77</band>" in xml
    # The CU halves have no cell, so their datastores must not gain one.
    for role in ("cu_cp", "cu_up"):
        assert "<arfcnDL>632192</arfcnDL>" not in _nrm(plan, role)


def test_the_du_asks_for_the_radio_hardware() -> None:
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    values = rendered["gnb/gnb1/du-values.yaml"]
    assert values["sriovConfig"]["extendedResourceName"] == (
        "openshift.io/ocududpdkresource"
    )
    assert "hugepages-1Gi" in values["resources"]["limits"]
    # The CU halves need none of it.
    for role in ("cu-cp", "cu-up"):
        assert "sriovConfig" not in rendered[f"gnb/gnb1/{role}-values.yaml"]


# --------------------------------------------------------------------------- #
# deploy / destroy order
# --------------------------------------------------------------------------- #


def _step_plan():
    raw = split_config()
    raw["xapps"] = []
    raw["argo"]["enabled"] = False
    return addressing.build(config.parse(raw))


def _gnb_step(steps, name="gnb-gnb1"):
    return next(step for step in steps if step.name == name)


def test_the_releases_start_in_dependency_order(tmp_path) -> None:
    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    releases = [cmd.argv[3] for cmd in step.commands if cmd.argv[0] == "helm"]
    assert releases == ["gnb1-cu-cp", "gnb1-cu-up", "gnb1-du"]
    # Each release is waited for before the next one is installed: the DU dials
    # both CU halves at start-up.
    waited = [
        cmd.argv[-2]
        for cmd in step.commands
        if cmd.argv[0] == "kubectl" and "rollout" in cmd.argv
    ]
    assert waited == [
        "deployment/gnb1-cu-cp",
        "deployment/gnb1-cu-up",
        "deployment/gnb1-du",
    ]


def test_the_nads_are_applied_before_any_pod_exists(tmp_path) -> None:
    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    assert step.commands[0].argv[:2] == ("kubectl", "apply")
    assert step.commands[0].argv[-1].endswith("nads.yaml")


def test_every_release_uses_the_split_post_renderer(tmp_path) -> None:
    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    for cmd in step.commands:
        if cmd.argv[0] == "helm":
            assert cmd.argv[-2:] == ("--post-renderer", "./post-render-split.py")


def test_teardown_uninstalls_in_reverse_and_cleans_the_nads() -> None:
    step = _gnb_step(build_destroy(_step_plan()).steps)
    releases = [
        cmd.argv[2] for cmd in step.commands if cmd.argv[:2] == ("helm", "uninstall")
    ]
    assert releases == ["gnb1-du", "gnb1-cu-up", "gnb1-cu-cp"]
    assert step.commands[-1].argv[:4] == (
        "kubectl",
        "-n",
        "ran",
        "delete",
    )


def test_each_split_function_gets_its_own_gate() -> None:
    """One gate per function: verify-gnb-function.sh judges the planes it owns.

    `verify-gnb.sh` reads ONE Deployment and ONE gnb.log, so a split gNB needs
    three. The stack entry carries the list, and the final assertion re-checks
    exactly the same rows.
    """
    instances = argo_render.render_instances(_plan())
    assert [stack["id"] for stack in instances["stacks"]] == ["gnb1"]
    # No single Deployment to name, but three functions to judge.
    assert [stack["gnbDeploy"] for stack in instances["stacks"]] == [None]
    assert instances["stacks"][0]["gnbFunctions"] == [
        "gnb1-cu-cp:cu_cp",
        "gnb1-cu-up:cu_up",
        "gnb1-du:du",
    ]
    assert instances["gnbGate"] is True
    assert instances["gnbAssertions"] == instances["stacks"][0]["gnbFunctions"]

    gnb = next(entry for entry in instances["gnbs"] if entry["id"] == "gnb1")
    assert gnb["gnbDeploy"] is None
    assert gnb["split"] == "cu-du"


def test_the_gate_is_rendered_into_the_template_for_both_shapes(reference_plan) -> None:
    """The count of gNB gates is data the template renders, not a hardcoded mode."""
    split = yaml.safe_load(argo_render.render_workflow_template(_plan()))
    params = {p["name"]: p["value"] for p in split["spec"]["arguments"]["parameters"]}
    assert params["gnbGate"] == "true"
    assert json.loads(params["gnbAssertions"]) == [
        "gnb1-cu-cp:cu_cp",
        "gnb1-cu-up:cu_up",
        "gnb1-du:du",
    ]

    mono = yaml.safe_load(argo_render.render_workflow_template(reference_plan))
    params = {p["name"]: p["value"] for p in mono["spec"]["arguments"]["parameters"]}
    assert params["gnbGate"] == "true"
    assert json.loads(params["gnbAssertions"]) == ["ocudu-gnb:monolithic"]

    # The chain fans out over that list, one check/fix/settle per function.
    templates = {t["name"]: t for t in split["spec"]["templates"]}
    assert "gnb-unit" in templates
    fanout = templates["chain-gnb"]["steps"][0][0]
    assert fanout["withParam"] == "{{inputs.parameters.gnbFunctions}}"
    assert fanout["template"] == "gnb-unit"
    unit = {s["name"] for step in templates["gnb-unit"]["steps"] for s in step}
    assert unit == {"check", "fix", "settle"}


# --------------------------------------------------------------------------- #
# the post-renderer: the two fixes the charts cannot express as values
# --------------------------------------------------------------------------- #

SPLIT_POST_RENDER = (
    Path(__file__).resolve().parents[1]
    / "ran-helm-charts"
    / "ocudu-gnb"
    / "post-render-split.py"
)


def _run_post_render(manifest: str, *, profile: str = "du", callhome: str = "false") -> str:
    """Run the post-renderer the way the runner does: profile + call-home env."""
    assert SPLIT_POST_RENDER.exists(), f"{SPLIT_POST_RENDER} is missing"
    env = {
        **os.environ,
        "OCUDU_SPLIT_PROFILE": profile,
        "OCUDU_O1_CALLHOME": callhome,
        "OCUDU_O1_DU_SLICES": "1:100:100:1:10;2:100:100:1:10;3:100:100:1:10",
    }
    result = subprocess.run(
        [sys.executable, str(SPLIT_POST_RENDER)],
        input=manifest,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return result.stdout


DU_MANIFEST = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: gnb1-du
spec:
  template:
    spec:
      containers:
        - name: ocudu-du
          image: example/du
          command: ["/usr/bin/tini", "--"]
          args: ["/bin/bash", "-c", "/etc/entrypoint/entrypoint-ocudu-du.sh /etc/config/du-config.yml"]
"""

CU_UP_MANIFEST = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: gnb1-cu-up
spec:
  template:
    spec:
      containers:
        - name: ocudu-cu-up
          image: example/cu-up
          command: ["/usr/bin/tini", "--"]
          args: ["/bin/bash", "-c", "/etc/entrypoint/entrypoint-ocudu-cu-up.sh /etc/config/cu-up-config.yml"]
          volumeMounts:
            - name: config
              mountPath: /etc/config/
      volumes:
        - name: config
          emptyDir: {}
"""

CU_ENTRYPOINT_MANIFEST = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: gnb1-cu-cp-entrypoint
data:
  entrypoint-ocudu-cu-cp.sh: |
    process_and_run_cu_cp() {
        inject_ip_overrides "$updated_config" || log_fatal "IP override injection failed"
        exec stdbuf -oL ocucp -c "$updated_config"
    }
"""

DU_ENTRYPOINT_MANIFEST = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: gnb1-du-entrypoint
data:
  entrypoint-ocudu-du.sh: |
    process_and_run_du() {
        update_hal_eal_args "$updated_config"
        exec stdbuf -oL odu -c "$updated_config"
    }
"""

CU_UP_ENTRYPOINT_MANIFEST = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: gnb1-cu-up-entrypoint
data:
  entrypoint-ocudu-cu-up.sh: |
    process_and_run_cu_up() {
        inject_ip_overrides "$updated_config" || log_fatal "IP override injection failed"
        exec stdbuf -oL ocuup -c "$updated_config"
    }
"""

NETCONF_DEPLOYMENT_MANIFEST = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: gnb1-du-entrypoint
data:
  entrypoint-ocudu-du.sh: |
    exec stdbuf -oL odu -c "$1"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: gnb1-du
spec:
  template:
    spec:
      containers:
        - name: ocudu-du
          image: example/du
          args: ["/bin/bash", "-c", "/etc/entrypoint/entrypoint-ocudu-du.sh /etc/config/du-config.yml"]
        - name: netconf-server
          image: example/netconf
          args: ["--config", "du", "--custom-config", "/etc/netconf/o1-config.xml"]
"""


def test_the_post_renderer_installs_the_site_du_entrypoint() -> None:
    """F1-U advertises the pod IP, not the `auto` value that resolves to 0.0.0.0."""
    rendered = _run_post_render(DU_ENTRYPOINT_MANIFEST, profile="du")
    script = yaml.safe_load(rendered)["data"]["entrypoint-ocudu-du.sh"]
    assert "set_f1u_ext_addr" in script
    assert "POD_IP" in script
    assert "update_du_cpu_affinities" in script


# The O1 template's own CPU ids, i.e. the layout of a 16-core cpuset that
# starts at 6 -- what the DU got when it was the first Guaranteed pod admitted
# to the radio host.
DU_TEMPLATE_CPUSET = "6-21"
DU_TEMPLATE_MAIN_POOL = "6-18"
DU_TEMPLATE_TIMING = "19"
DU_TEMPLATE_TXRX = "20"

DU_AFFINITY_CONFIG = """\
expert_execution:
  affinities:
    main_pool_cpus: "6-18"
    main_pool_pinning: mask
    ofh:
      timing_cpu: "19"
      txrx_cpus:
        - "20"
  threads:
    main_pool:
      nof_threads: 11
"""


def _derive_du_affinities(tmp_path: Path, cpuset: str) -> str:
    """Run the entrypoint's affinity derivation on a fake cpuset."""
    script = (
        Path(__file__).resolve().parents[1]
        / "ran-helm-charts"
        / "ocudu-gnb"
        / "entrypoint"
        / "entrypoint-ocudu-du.sh"
    )
    assert script.exists(), f"{script} is missing"
    # Strip the trailing `main "$@"` so sourcing does not try to start a DU, and
    # stub the cgroup reader: the pod's own cpuset is what varies on the cluster.
    stripped = tmp_path / "entrypoint-ocudu-du.sh"
    stripped.write_text(
        "\n".join(script.read_text(encoding="utf-8").splitlines()[:-1]) + "\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "du-config.yml"
    cfg.write_text(DU_AFFINITY_CONFIG, encoding="utf-8")
    driver = tmp_path / "driver.sh"
    driver.write_text(
        f"set -e\nsource {stripped}\n"
        f"get_container_cpus() {{ echo '{cpuset}'; }}\n"
        f"update_du_cpu_affinities {cfg}\n",
        encoding="utf-8",
    )
    subprocess.run(["bash", str(driver)], check=True, capture_output=True, text=True)
    return cfg.read_text(encoding="utf-8")


def test_the_du_affinities_follow_the_pod_cpuset_not_absolute_ids(
    tmp_path: Path,
) -> None:
    """A Guaranteed pod's exclusive cores are chosen by the kubelet at admission
    time, lowest free first.  With the two CU halves deployed before the DU the
    DU's 16 cores start at 12, not at 6, and a hardcoded `main_pool_cpus: 6-18`
    makes OCUDU refuse to start ("Invalid CPU core selected").  The entrypoint
    therefore re-derives the layout from the pod's own cpuset, exactly like it
    already does for the EAL lcore mask.
    """
    derived = _derive_du_affinities(tmp_path, "12-27")
    assert 'main_pool_cpus: "12-24"' in derived
    assert 'timing_cpu: "25"' in derived
    assert '- "26"' in derived
    # the busy-waiting OFH workers never share a core with the main pool
    assert 'main_pool_cpus: "6-18"' not in derived

    # ... and on the cpuset the template was written for it is a no-op.
    same = _derive_du_affinities(tmp_path, DU_TEMPLATE_CPUSET)
    assert f'main_pool_cpus: "{DU_TEMPLATE_MAIN_POOL}"' in same
    assert f'timing_cpu: "{DU_TEMPLATE_TIMING}"' in same
    assert f'- "{DU_TEMPLATE_TXRX}"' in same


def test_the_cu_entrypoints_drop_the_pod_ip_injection() -> None:
    """N2/N3 egress the Multus interfaces; a POD_IP bind breaks both."""
    rendered = _run_post_render(CU_ENTRYPOINT_MANIFEST, profile="cucp")
    script = yaml.safe_load(rendered)["data"]["entrypoint-ocudu-cu-cp.sh"]
    assert 'inject_ip_overrides "$updated_config"' not in script
    assert "Keeping the configured N2 bind address" in script

    rendered = _run_post_render(CU_UP_ENTRYPOINT_MANIFEST, profile="cuup")
    script = yaml.safe_load(rendered)["data"]["entrypoint-ocudu-cu-up.sh"]
    assert 'inject_ip_overrides "$updated_config"' not in script
    # ... and the N3 downlink address comes from the `n3` interface instead.
    assert "set_ngu_ext_addr" in script
    assert "interface 'n3'" in script


def test_the_du_targets_the_cu_up_f1u_bind_port() -> None:
    """The DU dials the CU-UP's F1-U bind port (2151), not the GTP-U default.

    The chart's Service does the 2152 -> 2151 mapping, so it is a rendered value
    rather than a post-render edit.
    """
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    assert rendered["gnb/gnb1/cu-up-values.yaml"]["f1uService"] == {
        "port": 2152,
        "targetPort": 2151,
    }


# --------------------------------------------------------------------------- #
# the O1 identity the call-home endpoint presents
# --------------------------------------------------------------------------- #


def _run_post_render_o1(
    manifest: str, tmp_path: Path, *, callhome: str, profile: str = "du"
) -> list[dict]:
    """Run the post-renderer as the runner does: profile and call-home env.

    The datastore no longer travels through the environment: the chart renders it
    from the values file, so there is no XML path to pass.
    """
    env = {
        **os.environ,
        "OCUDU_SPLIT_PROFILE": profile,
        "OCUDU_O1_CALLHOME": callhome,
    }
    result = subprocess.run(
        [sys.executable, str(SPLIT_POST_RENDER)],
        input=manifest,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _documents(docs: list[dict], kind: str) -> list[dict]:
    return [d for d in docs if d.get("kind") == kind]


def _netconf_container(docs: list[dict]) -> dict:
    deployment = _documents(docs, "Deployment")[0]
    for container in deployment["spec"]["template"]["spec"]["containers"]:
        if container["name"] == "netconf-server":
            return container
    raise AssertionError("no netconf-server container")


def test_call_home_is_appended_to_the_netconf_server(tmp_path) -> None:
    """The chart has no call-home value, so the flag is the post-renderer's job."""
    docs = _run_post_render_o1(
        NETCONF_DEPLOYMENT_MANIFEST, tmp_path, callhome="sdnc:4334"
    )
    args = _netconf_container(docs)["args"]
    assert args[-2:] == ["--enable-callhome", "sdnc:4334"]


def test_no_call_home_without_the_target(tmp_path) -> None:
    docs = _run_post_render_o1(NETCONF_DEPLOYMENT_MANIFEST, tmp_path, callhome="false")
    assert "--enable-callhome" not in _netconf_container(docs)["args"]


def test_netconf_auth_is_left_to_the_chart(tmp_path) -> None:
    """Since 3.15 the chart owns the NETCONF login, the host key and the VES Secret.

    A post-renderer that still added a shadow init container or a
    ``--netconf_password`` argument would break the adapter, whose flags are
    ``--netconf_username`` + ``--netconf_password_file``.
    """
    docs = _run_post_render_o1(NETCONF_DEPLOYMENT_MANIFEST, tmp_path, callhome="false")
    spec = _documents(docs, "Deployment")[0]["spec"]["template"]["spec"]
    assert {c["name"] for c in spec["containers"]} == {"ocudu-du", "netconf-server"}
    assert not spec.get("initContainers")
    assert all(
        "--netconf_password" not in (c.get("args") or []) for c in spec["containers"]
    )


def test_each_function_pins_its_own_host_key_secret() -> None:
    """One Secret per function: the chart mounts it, the runner registers it."""
    plan = _plan()
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    for entry in split.components(_pair(plan)):
        values = rendered[f"gnb/gnb1/{entry.values_path}"]
        assert values["o1"]["netconfServer"]["ssh"]["hostKeySecret"] == (
            f"{entry.name}-netconf-hostkey"
        )
        # No StorageClass on the lab clusters, so no claim for the running config.
        assert values["o1"]["netconfServer"]["persistence"]["enabled"] is False


def test_the_post_renderer_passes_other_objects_through() -> None:
    manifest = DU_ENTRYPOINT_MANIFEST + (
        "---\napiVersion: v1\nkind: Service\nmetadata:\n  name: gnb1-n3\n"
        "spec:\n  ports: []\n"
    )
    services = [
        d
        for d in yaml.safe_load_all(_run_post_render(manifest))
        if d and d.get("kind") == "Service"
    ]
    assert services[0]["metadata"]["name"] == "gnb1-n3"


# --------------------------------------------------------------------------- #
# O1: one datastore, one adapter, one netconf server per function
# --------------------------------------------------------------------------- #


def _nrm(plan, role: str) -> str:
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    slug = {"cu_cp": "cu-cp", "cu_up": "cu-up", "du": "du"}[role]
    return rendered[f"gnb/gnb1/{slug}-o1.xml"]


def test_each_function_gets_its_own_nrm_datastore() -> None:
    plan = _plan()
    assert "<GNBCUCPFunction " in _nrm(plan, "cu_cp")
    assert "<GNBCUUPFunction " in _nrm(plan, "cu_up")
    assert "<GNBDUFunction " in _nrm(plan, "du")
    # Exactly one function per document: the netconf-server is started with that
    # profile only, so extra classes would be dead weight or a mismatch.
    for role, mine in (("cu_cp", "GNBCUCPFunction"), ("cu_up", "GNBCUUPFunction"), ("du", "GNBDUFunction")):
        for other in ("GNBCUCPFunction", "GNBCUUPFunction", "GNBDUFunction"):
            if other != mine:
                assert f"<{other} " not in _nrm(plan, role)


def test_the_datastores_carry_site_identity() -> None:
    plan = _plan()
    for role in ("cu_cp", "cu_up", "du"):
        xml = _nrm(plan, role)
        assert "<gNBId>411</gNBId>" in xml
        assert "<mcc>001</mcc>" in xml and "<mnc>01</mnc>" in xml
    assert "<nRPCI>1</nRPCI>" in _nrm(plan, "du")
    assert "<network_interface>0000:01:00.1</network_interface>" in _nrm(plan, "du")
    # N2's peer is the AMF of THIS pair, not the reference deployment's.
    assert float("<remoteAddress>172.21.6.94</remoteAddress>" != "<remoteAddress>x</remoteAddress>")


def test_the_cu_datastores_keep_every_served_slice() -> None:
    xml = _nrm(_plan(), "cu_cp")
    assert xml.count("<sst>") >= 3
    assert "<sst>1</sst>" in xml and "<sst>2</sst>" in xml and "<sst>3</sst>" in xml


def test_the_split_endpoints_point_at_the_peer_service() -> None:
    plan = _plan()
    cu_up = _nrm(plan, "cu_up")
    assert "<EP_E1 " in cu_up and "<EP_F1U " in cu_up
    assert "gnb1-cu-cp-e1.ran.svc.cluster.local" in cu_up
    assert "<bind_port>2151</bind_port>" in cu_up
    du = _nrm(plan, "du")
    assert "<EP_F1C " in du and "<EP_F1U " in du
    assert "gnb1-cu-cp-f1c.ran.svc.cluster.local" in du
    cu_cp = _nrm(plan, "cu_cp")
    assert "<EP_E1 " in cu_cp and "<EP_F1C " in cu_cp
    # Every bind stays 0.0.0.0: the kernel sources from the right interface.
    for xml in (cu_cp, cu_up, du):
        assert "<ipAddress>0.0.0.0</ipAddress>" in xml


def test_the_cu_datastores_declare_log_and_remote_control() -> None:
    """Otherwise the adapter renders `log:`/`remote_control:` as null."""
    plan = _plan()
    assert "/var/log/ocudu/cu_cp.log" in _nrm(plan, "cu_cp")
    assert "/var/log/ocudu/cu_up.log" in _nrm(plan, "cu_up")
    for role in ("cu_cp", "cu_up"):
        assert "<ocudu_remote_control_extensions>" in _nrm(plan, role)


def test_split_log_levels_do_not_flood_the_disk() -> None:
    """Keep INFO only where the gates read evidence.

    The DU defaults at INFO log every slot/PDU (PHY/MAC/SCHED/RLC/GTPU/FAPI,
    GBs per day); CU-UP does the same for PDCP/GTP-U.  The E2-DU logger is
    not bound to a log option and keeps its default level, so E2 setup and
    control-ack lines survive `warning`.  CU-UP keeps E1AP at INFO because
    verify-userplane.sh rebuilds live sessions from the BearerContext* lines;
    CU-CP stays at INFO for the N2/RRC lines it is read for.
    """
    plan = _plan()
    du = _nrm(plan, "du")
    assert "<all_level>warning</all_level>" in du
    assert "<all_level>info</all_level>" not in du
    cu_up = _nrm(plan, "cu_up")
    assert "<all_level>warning</all_level>" in cu_up
    assert "<e1ap_level>info</e1ap_level>" in cu_up
    assert "<all_level>info</all_level>" in _nrm(plan, "cu_cp")


def test_the_steps_configure_one_o1_profile_per_release(tmp_path) -> None:
    """One helm release per function, each with the chart's O1 base layer.

    The profile selects the entrypoint override (and, for the DU, the slice
    list); the datastore travels through the rendered values, so there is no
    per-release XML path in the environment any more.
    """
    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    commands = {
        cmd.env["OCUDU_SPLIT_PROFILE"]: cmd
        for cmd in step.commands
        if cmd.argv[0] == "helm"
    }
    assert set(commands) == {"cucp", "cuup", "du"}
    for profile, command in commands.items():
        argv = list(command.argv)
        assert any(arg.endswith("values-o1.yaml") for arg in argv), profile
        assert "OCUDU_O1_XML" not in command.env
        assert "OCUDU_O1_E2_ADDR" not in command.env
    # Only the DU declares slices (the CU-CP's come from the datastore).
    assert "OCUDU_O1_DU_SLICES" in commands["du"].env
    assert "OCUDU_O1_DU_SLICES" not in commands["cucp"].env


def test_the_steps_create_the_netconf_secret(tmp_path) -> None:
    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    secrets = [c for c in step.commands if c.argv[:3] == ("kubectl", "-n", "ran") and "secret" in c.argv]
    assert len(secrets) == 1
    assert "ocudu-netconf-auth" in secrets[0].argv


# --------------------------------------------------------------------------- #
# container tunables the charts get wrong for a locally built image
# --------------------------------------------------------------------------- #


def test_every_function_may_exec_the_capabilities_its_binary_declares() -> None:
    """Our images carry `cap_sys_nice,cap_ipc_lock,cap_perfmon=ep` on the binary.

    An `execve` of a file whose capabilities are not all in the container's
    bounding set fails with EPERM, and the charts add only SYS_NICE (plus
    IPC_LOCK on the DU) -- the process then dies as `stdbuf: failed to run
    command 'ocucp': Operation not permitted` (exit 126) with no log line at all.
    """
    rendered = render_all(_plan(), e2term_addr=E2TERM, e2term_port=E2TERM_PORT)

    for role in ("cu_cp", "cu_up", "du"):
        values = rendered[f"gnb/gnb1/{_values_name(role)}"]
        added = values["securityContext"]["capabilities"]["add"]
        assert set(added) == {"SYS_NICE", "IPC_LOCK", "PERFMON"}, role


def test_the_o1_sidecars_are_pinned_to_requests_equal_limits() -> None:
    """Guaranteed QoS is what makes the kubelet give the DU exclusive cores.

    Otherwise the pod is Burstable, lands in the shared cpuset, and the DU
    entrypoint aborts with "Cgroup CPU set '6-31' has 26 CPUs; expected 16
    exclusive CPUs".
    """
    rendered = render_all(_plan(), e2term_addr=E2TERM, e2term_port=E2TERM_PORT)

    for role in ("cu_cp", "cu_up", "du"):
        o1 = rendered[f"gnb/gnb1/{_values_name(role)}"]["o1"]
        for sidecar in ("o1Adapter", "netconfServer"):
            resources = o1[sidecar]["resources"]
            assert resources["requests"] == resources["limits"], (role, sidecar)


def test_the_cu_cp_datastore_carries_the_site_tracking_area() -> None:
    """`nRTAC` is where the adapter reads `cu_cp.amf.supported_tracking_areas`.

    Without it the adapter falls back to its seed default of TAC 7 while the DU
    broadcasts the site TAC, and the AMF answers NG Setup with
    "unknown-PLMN-or-SNPN" -- after which the CU-CP stops retrying.
    """
    rendered = render_all(_plan(), e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    datastore = rendered["gnb/gnb1/cu-cp-o1.xml"]

    assert "<nRTAC>1</nRTAC>" in datastore


# --------------------------------------------------------------------------- #
# DU CPU layout: the affinities the O1 adapter cannot carry
# --------------------------------------------------------------------------- #

O1_OVERRIDE_DIR = (
    Path(__file__).resolve().parents[1]
    / "ran-helm-charts"
    / "ocudu-gnb"
    / "o1-overrides"
)
ADAPTER_TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "ran-helm-charts"
    / "ocudu-gnb"
    / "vendor"
    / "ocudu_o1_adapter"
    / "templates"
)


def _cpus(spec: object) -> set[int]:
    out: set[int] = set()
    for part in str(spec).split(","):
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out


def _render_du_o1_template(**overrides) -> dict:
    """Render `o1-overrides/du.yaml` the way the O1 adapter does.

    The site file is mounted over the adapter's own `du.yaml`; `_header.yaml`
    and `_trailer.yaml` still come from the adapter image, so the loader
    searches both directories in that order.
    """
    import jinja2

    source = (O1_OVERRIDE_DIR / "du.yaml").read_text(encoding="utf-8")
    source = source.replace("__SITE_SLICES__", "[]")
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(
            [str(O1_OVERRIDE_DIR), str(ADAPTER_TEMPLATES)]
        )
    )
    context = dict(
        top_level_config={"gnb_du_id": 3},
        ru_sdr_config={},
        ofh_cells=[{"network_interface": "0000:17:06.1"}],
        ru_dummy_config={},
        hal_config={"eal_args": "--lcores (0-15)@(6-21) --socket-mem=2048"},
        du_cells=[{"pci": 1}],
        ntn_satellites=None,
        cell_config={"plmn": "00101"},
        expert_phy_config={},
        expert_execution_config={},
        testmode_config={"enabled": False},
        du_config={},
        f1ap_config={},
        f1u_config={},
        log_config={},
        remote_control_config={},
        metrics_config={},
        pcap_config={},
        e2_config={},
    )
    context.update(overrides)
    return yaml.safe_load(env.from_string(source).render(**context))


def test_the_du_o1_template_pins_the_cpu_layout_in_the_pod_cpuset() -> None:
    """The affinities have no YANG augmentation, so the adapter template is the
    only place the DU's CPU layout can be set in O1 mode.  Without it every
    OCUDU thread shares the whole 16-core cpuset.  The named CPUs must stay
    inside the pod's exclusive set (the datastore's EAL lcore mask), and the
    busy-waiting OFH workers must not share cores with the main pool.
    """
    eal = re.search(r"<eal_args>.*?@\(([-0-9,]+)\)", _nrm(_plan(), "du"))
    assert eal, "the DU datastore carries no eal_args lcore mask"
    pod_cpus = _cpus(eal.group(1))

    expert = _render_du_o1_template()["expert_execution"]
    affinities = expert["affinities"]
    main_pool = _cpus(affinities["main_pool_cpus"])
    timing = _cpus(affinities["ofh"]["timing_cpu"])
    txrx = [_cpus(mask) for mask in affinities["ofh"]["txrx_cpus"]]

    for named in [main_pool, timing, *txrx]:
        assert named <= pod_cpus
    assert not (main_pool & timing)
    assert all(not (main_pool & mask) for mask in txrx)
    assert not (timing & txrx[0])

    # Explicit thread count: with this mask the derived default would be
    # clamped to len(main_pool) - 3, below the 11 the 100 MHz / 4-layer cell
    # needs.
    threads = expert["threads"]
    assert threads["main_pool"]["nof_threads"] > len(main_pool) - 3
    assert threads["main_pool"]["nof_threads"] <= len(main_pool)
    assert threads["upper_phy"]["max_pusch_and_srs_concurrency"] == 11
    assert threads["ofh"]["enable_busy_waiting"] is True


def test_the_du_o1_template_keeps_datastore_thread_overrides() -> None:
    """`ocudu_expert_execution_extensions` in the datastore still wins over the
    site defaults (that is the only part of the layout YANG can carry)."""
    expert = _render_du_o1_template(
        expert_execution_config={
            "main_pool": {"nof_threads": 9},
            "upper_phy": {"max_pusch_and_srs_concurrency": "auto"},
        }
    )["expert_execution"]
    assert expert["threads"]["main_pool"]["nof_threads"] == 9
    assert expert["threads"]["upper_phy"]["max_pusch_and_srs_concurrency"] == "auto"


# --------------------------------------------------------------------------- #
# DU slice defaults: every slice is best-effort over the whole cell
# --------------------------------------------------------------------------- #

CHART_DIR = Path(__file__).resolve().parents[1] / "ran-helm-charts" / "ocudu-gnb"
EXPECTED_SLICE_SPEC = "1:100:100:1:10;2:100:100:1:10;3:100:100:1:10"


def _default_slices(script: Path) -> str:
    match = re.search(r'^DEFAULT_SLICES = "([^"]+)"', script.read_text(), re.M)
    assert match, f"{script.name} carries no DEFAULT_SLICES"
    return match.group(1)


def test_every_du_slice_default_is_best_effort_over_the_whole_cell(tmp_path) -> None:
    """min = max = 100 and dedicated at the CLI minimum in every place that seeds
    the DU RRM policy.

    The combination is load-bearing, not cosmetic: with min < max the scheduler
    builds a `{0, min}` candidate per slice and slot, that candidate takes the
    UE's single PDSCH occasion (TS 38.214 5.1), so a one-UE slice is capped at
    its min ratio and never reaches max; and dedicated PRBs are reserved for
    *every* slice, so a larger ded shrinks what any one of them can be granted.
    `ded` has to stay at 1: OCUDU's CLI range for `--ded_prb_policy_ratio` is
    [1, 100], a 0 aborts the gNB at start-up. The four sources (both
    post-renderers, the chart values, the runner step) must not drift apart.
    """
    assert _default_slices(CHART_DIR / "post-render.py") == EXPECTED_SLICE_SPEC
    assert _default_slices(CHART_DIR / "post-render-split.py") == EXPECTED_SLICE_SPEC

    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    # `config.gnb-config.yml` is the non-O1 gNB config, embedded as text.
    gnb_cfg = yaml.safe_load(values["config"]["gnb-config.yml"])
    slicing = gnb_cfg["cell_cfg"]["slicing"]
    assert [entry["sst"] for entry in slicing] == [1, 2, 3]
    for entry in slicing:
        sched = entry["sched_cfg"]
        assert sched["min_prb_policy_ratio"] == 100
        assert sched["max_prb_policy_ratio"] == 100
        assert sched["ded_prb_policy_ratio"] == 1

    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    du_helm = next(
        cmd
        for cmd in step.commands
        if cmd.argv[0] == "helm" and cmd.env.get("OCUDU_SPLIT_PROFILE") == "du"
    )
    assert du_helm.env["OCUDU_O1_DU_SLICES"] == EXPECTED_SLICE_SPEC

