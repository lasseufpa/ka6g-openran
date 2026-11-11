"""Both core topologies at once: a shared core and a dedicated core.

gnb1 + gnb2 -> core1, gnb3 -> core2.  This catches an implementation that only
handles one shape -- "one core per radio" (the old per-pair plan) or "exactly one
core" (which would silently co-locate two unrelated cores).
"""

from __future__ import annotations

import json
import re

from runner import addressing
from runner.render import render_all
from runner.render import mininet as mininet_render
from runner.render import topology as topology_render
from runner.steps import build_deploy
from runner.render import write


def test_cores_and_radios_are_counted_independently(mixed_core_plan) -> None:
    assert [c.core.id for c in mixed_core_plan.cores] == ["core1", "core2"]
    assert [c.gnb_count for c in mixed_core_plan.cores] == [2, 1]
    assert [p.pair.gnb.id for p in mixed_core_plan.pairs] == ["gnb1", "gnb2", "gnb3"]


def test_shared_core_is_shared_and_dedicated_core_is_not(mixed_core_plan) -> None:
    gnb1, gnb2, gnb3 = mixed_core_plan.pairs

    # gnb1 and gnb2 share every core-scoped value ...
    for attr in (
        "amf_n2_ip",
        "upf_n3_ip",
        "n2_block",
        "n3_block",
        "ue_pool_data",
        "ue_pool_ims",
        "webui_nodeport",
    ):
        assert getattr(gnb1, attr) == getattr(gnb2, attr), attr
        assert getattr(gnb1, attr) != getattr(gnb3, attr), attr

    # ... while their radio-scoped addressing stays distinct.
    assert gnb1.n2_access_net != gnb2.n2_access_net
    assert gnb1.vlan_n3 != gnb2.vlan_n3
    assert gnb1.gnb_direct_n2_ip != gnb2.gnb_direct_n2_ip


def test_second_core_starts_after_the_first(mixed_core_plan) -> None:
    """A shared core must not push the next core's blocks forward."""
    core1 = mixed_core_plan.core("core1")
    core2 = mixed_core_plan.core("core2")
    assert (core1.n2_block, core1.n3_block) == ("172.21.4.0/22", "172.21.8.0/22")
    assert (core2.n2_block, core2.n3_block) == ("172.21.12.0/22", "172.21.16.0/22")


def test_topology_has_one_host_pair_per_core_and_one_host_per_radio(
    mixed_core_plan,
) -> None:
    document = topology_render.render_topology(mixed_core_plan)
    hosts = {k: v for k, v in document["nodes"].items() if v["type"] == "host"}

    by_type: dict[str, int] = {}
    for node in hosts.values():
        by_type[node["labels"]["nf_type"]] = by_type.get(node["labels"]["nf_type"], 0) + 1
    assert by_type == {"gnb": 3, "amf": 2, "upf": 2}

    # The shared AMF host serves two radios; the dedicated one serves a single
    # radio.  Their multus interfaces are distinct.
    amf_hosts = [v for v in hosts.values() if v["labels"]["nf_type"] == "amf"]
    interfaces = sorted(next(iter(v["interfaces"])) for v in amf_hosts)
    assert interfaces == ["n2-amf", "n2-amf-2"]
    assert len(amf_hosts[0]["routes"]) + len(amf_hosts[1]["routes"]) == 3


def test_mininet_pod_gets_one_interface_set_per_entity(mixed_core_plan) -> None:
    annotation = mininet_render.render(mixed_core_plan)["podAnnotations"][
        "k8s.v1.cni.cncf.io/networks"
    ]
    interfaces = [json.loads(x)["interface"] for x in re.findall(r"\{[^}]*\}", annotation)]

    # 2 core-side (one per core) + 2 radio-side per radio.
    assert len(interfaces) == 2 * 2 + 3 * 2
    assert sorted(i for i in interfaces if i.startswith("n2-amf")) == ["n2-amf", "n2-amf-2"]
    assert sorted(i for i in interfaces if i.startswith("n3-upf")) == ["n3-upf", "n3-upf-2"]
    assert sorted(i for i in interfaces if i.startswith("n2-gnb")) == [
        "n2-gnb",
        "n2-gnb-2",
        "n2-gnb-3",
    ]


def test_one_release_per_core_three_gnb_releases(mixed_core_plan, tmp_path) -> None:
    rendered = render_all(mixed_core_plan)
    write(rendered, tmp_path)
    deploy = build_deploy(
        mixed_core_plan, tmp_path, descriptors=rendered["xapps/descriptors.json"]
    )
    names = deploy.step_names()

    assert names.count("core-core1") == 1
    assert names.count("core-core2") == 1
    assert [n for n in names if n.startswith("gnb-")] == [
        "gnb-gnb1",
        "gnb-gnb2",
        "gnb-gnb3",
    ]
    assert names.index("core-core1") < names.index("gnb-gnb3")


def test_argo_catalog_reports_the_sharing(mixed_core_plan) -> None:
    from runner.render import argo as argo_render

    catalog = argo_render.render_instances(mixed_core_plan)
    assert [c["gnbs"] for c in catalog["cores"]] == [["gnb1", "gnb2"], ["gnb3"]]
    assert [(s["nsCore"], s["nsRan"]) for s in catalog["stacks"]] == [
        ("core", "ran"),
        ("core", "ran-2"),
        ("core-2", "ran-3"),
    ]
    # Only the namespaces that are not in ops/argo/rbac.yaml are generated.
    extra = [o["metadata"]["namespace"] for o in argo_render.render_rbac(mixed_core_plan)]
    assert sorted(set(extra)) == ["core-2", "ran-2", "ran-3"]
