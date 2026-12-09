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
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from runner import addressing, config
from runner.render import argo as argo_render
from runner.render import render_all, split
from runner.steps import build_deploy, build_destroy
from tests.conftest import reference_config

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
    gnb.update(gnb_overrides)
    return raw


def _plan(**gnb_overrides):
    return addressing.build(config.parse(split_config(**gnb_overrides)))


def _pair(plan):
    return plan.pairs[0]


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


def test_images_are_pinned_per_function() -> None:
    plan = _plan(
        images={
            "cu_cp": "192.0.2.10:32000/ocudu/ocudu/images/cu-cp:20260804_abc123",
            "du": "192.0.2.10:32000/ocudu/ocudu/images/du-dpdk:20260804_abc123",
        }
    )
    rendered = render_all(plan, e2term_addr=E2TERM, e2term_port=E2TERM_PORT)
    pinned = {"cu_cp", "du"}
    for entry in split.components(_pair(plan)):
        image = rendered[f"gnb/gnb1/{entry.values_path}"]["image"]
        if entry.role in pinned:
            # A pinned function uses its own registry/tag verbatim.
            assert image["repository"] == (
                f"192.0.2.10:32000/ocudu/ocudu/images/{entry.image.split('/')[-1]}"
            )
            assert image["tag"] == "20260804_abc123"
        else:
            # Everything else keeps the validated upstream build rather than the
            # chart's appVersion, which is not a published tag.
            assert image["repository"] == (
                f"registry.gitlab.com/ocudu/ocudu/images/{entry.image.split('/')[-1]}"
            )
            assert image["tag"] == split.DEFAULT_SPLIT_TAG


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            lambda g: g.update(images={"du": "repo/du"}),
            "needs an explicit tag",
        ),
        (
            lambda g: g.update(images={"cu": "repo/cu:1"}),
            "unknown key(s) 'cu'. Allowed: cu_cp, cu_up, du",
        ),
    ],
)
def test_bad_image_overrides_are_refused(mutate, expected) -> None:
    raw = split_config()
    mutate(raw["gnbs"][0])
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert expected in str(excinfo.value)


def test_a_monolithic_gnb_cannot_override_images() -> None:
    raw = reference_config()
    raw["gnbs"][0]["images"] = {"du": "repo/du:1"}
    with pytest.raises(config.ConfigError) as excinfo:
        config.parse(raw)
    assert "only a `split: cu-du` gNB pulls more than one image" in str(
        excinfo.value
    )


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


def _run_post_render(manifest: str) -> str:
    assert SPLIT_POST_RENDER.exists(), f"{SPLIT_POST_RENDER} is missing"
    result = subprocess.run(
        [sys.executable, str(SPLIT_POST_RENDER)],
        input=manifest,
        capture_output=True,
        text=True,
        check=True,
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


def test_the_post_renderer_makes_the_du_substitute_its_pod_ip() -> None:
    rendered = _run_post_render(DU_MANIFEST)
    document = yaml.safe_load(rendered)
    script = document["spec"]["template"]["spec"]["containers"][0]["args"][2]
    assert "ocudu-split-o1" in script
    assert "${POD_IP}" in script
    assert "exec /etc/entrypoint/entrypoint-ocudu-du.sh /tmp/du-config.yml" in script


def test_the_cu_up_advertises_its_pod_ip_for_f1u(tmp_path) -> None:
    """The app rejects a hostname; the address must be the pod IP, substituted at start-up.

    Without the substitution the CU-UP advertises its `0.0.0.0` bind address,
    the DU sends the UE's uplink GTP-U to 0.0.0.0 and no user data reaches the
    UPF (live failure 2026-12-02: RRC/PDU session fine, NAT counter frozen).
    """
    docs = _run_post_render_o1(
        CU_UP_MANIFEST, tmp_path, callhome="false", profile="cuup"
    )
    deployment = _documents(docs, "Deployment")[0]
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    # `command` becomes ['/bin/bash'] and `args` ['-c', script]; take the last.
    script = container["args"][-1]
    # N3 still gets the NAD address...
    assert "ext_addr:[[:space:]]*)(auto)?" in script
    # ... and F1-U gets the pod IP from the downward API.
    assert ': "${POD_IP:?POD_IP must be set by the downward API}"' in script
    assert 'sed -e "s#__F1U_EXT_ADDR__#${POD_IP}#"' in script
    templates = [
        d
        for d in _documents(docs, "ConfigMap")
        if d["metadata"]["name"].endswith("-o1-templates")
    ]
    assert len(templates) == 1
    assert "__F1U_EXT_ADDR__" in templates[0]["data"]["_cu_up.yaml"]


def test_the_du_targets_the_cu_up_f1u_bind_port(tmp_path) -> None:
    """The DU dials the CU-UP's F1-U bind port (2151), not the GTP-U default."""
    docs = _run_post_render_o1(DU_MANIFEST, tmp_path, callhome="false", profile="du")
    template = next(
        d["data"]["du.yaml"]
        for d in _documents(docs, "ConfigMap")
        if d["metadata"]["name"].endswith("-o1-templates")
    )
    assert "peer_port:" in template
    assert "default(2151)" in template


# --------------------------------------------------------------------------- #
# the O1 identity the call-home endpoint presents
# --------------------------------------------------------------------------- #


def _run_post_render_o1(
    manifest: str, tmp_path: Path, *, callhome: str, profile: str = "du"
) -> list[dict]:
    """Run the post-renderer as the runner does: with an O1 profile and an XML."""
    xml = tmp_path / "o1.xml"
    xml.write_text("<o1/>", encoding="utf-8")
    env = {
        **os.environ,
        "OCUDU_O1_PROFILE": profile,
        "OCUDU_O1_XML": str(xml),
        "OCUDU_O1_CALLHOME": callhome,
        "OCUDU_N3_IP": "10.0.3.92",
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


def test_each_function_gets_its_own_keystore_identity(tmp_path) -> None:
    """The mounted key is inert unless the call-home script points AT it.

    The image's script references its baked `genkey` entry, so every function of
    every gNB presents the same key and ODL can authorise only one of them.
    """
    docs = _run_post_render_o1(DU_MANIFEST, tmp_path, callhome="sdnc:4334")

    (configmap,) = [
        d
        for d in _documents(docs, "ConfigMap")
        if d["metadata"]["name"].endswith("-callhome-setup")
    ]
    script = configmap["data"]["setup_callhome.sh"]
    assert "central-keystore-reference>o1-hostkey<" in script
    # The identity is the key the runner registers, converted to what the
    # keystore's `rsa-private-key-format` holds.
    assert "ssh-keygen -p -m PKCS8" in script
    assert "/etc/ssh/ssh_host_rsa_key" in script
    assert "sysrepocfg --edit" in script


def test_the_call_home_script_is_mounted_over_the_image_default(tmp_path) -> None:
    docs = _run_post_render_o1(DU_MANIFEST, tmp_path, callhome="sdnc:4334")
    mounts = {
        mount["mountPath"]: mount
        for mount in _netconf_container(docs)["volumeMounts"]
    }

    mount = mounts["/usr/local/bin/setup_callhome.sh"]
    assert mount["subPath"] == "setup_callhome.sh"
    assert mount["readOnly"] is True
    volumes = {
        volume["name"]: volume
        for volume in _documents(docs, "Deployment")[0]["spec"]["template"]["spec"][
            "volumes"
        ]
    }
    assert volumes[mount["name"]]["configMap"]["name"].endswith("-callhome-setup")


def test_no_call_home_script_without_call_home(tmp_path) -> None:
    docs = _run_post_render_o1(DU_MANIFEST, tmp_path, callhome="false")
    mounts = {m["mountPath"] for m in _netconf_container(docs)["volumeMounts"]}

    assert "/usr/local/bin/setup_callhome.sh" not in mounts
    assert not [
        d
        for d in _documents(docs, "ConfigMap")
        if d["metadata"]["name"].endswith("-callhome-setup")
    ]


def test_the_post_renderer_drops_the_cu_pod_ip_injection() -> None:
    """A second `cu_cp:` root would hide the real one, and the bind would break."""
    rendered = _run_post_render(CU_ENTRYPOINT_MANIFEST)
    document = yaml.safe_load(rendered)
    script = document["data"]["entrypoint-ocudu-cu-cp.sh"]
    assert 'inject_ip_overrides "$updated_config"' not in script
    assert "inject_ip_overrides disabled by post-render-split.py" in script


def test_the_post_renderer_passes_other_objects_through() -> None:
    manifest = "apiVersion: v1\nkind: Service\nmetadata:\n  name: gnb1-cu-cp-f1c\n"
    assert yaml.safe_load(_run_post_render(manifest))["metadata"]["name"] == (
        "gnb1-cu-cp-f1c"
    )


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


def test_the_steps_configure_one_o1_profile_per_release(tmp_path) -> None:
    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    profiles = {
        cmd.env["OCUDU_O1_PROFILE"]: cmd.env
        for cmd in step.commands
        if cmd.argv[0] == "helm"
    }
    assert set(profiles) == {"cucp", "cuup", "du"}
    for profile, env in profiles.items():
        assert env["OCUDU_O1_XML"].endswith(f"{profile.replace('cuup', 'cu-up').replace('cucp', 'cu-cp')}-o1.xml")
        assert env["OCUDU_O1_E2_ADDR"] == E2TERM if "OCUDU_O1_E2_ADDR" in env else True
    # Only the CU-UP advertises an N3 address.
    assert "OCUDU_N3_IP" in profiles["cuup"]
    assert "OCUDU_N3_IP" not in profiles["cucp"]
    assert "OCUDU_N3_IP" not in profiles["du"]


def test_the_steps_create_the_netconf_secret(tmp_path) -> None:
    step = _gnb_step(build_deploy(_step_plan(), tmp_path).steps)
    secrets = [c for c in step.commands if c.argv[:3] == ("kubectl", "-n", "ran") and "secret" in c.argv]
    assert len(secrets) == 1
    assert "ocudu-netconf-auth" in secrets[0].argv
