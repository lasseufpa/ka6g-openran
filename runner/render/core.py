"""Open5GS chart values (sparse override) for one core.

Only the keys the runner owns are emitted -- the chart's own ``values.yaml``
stays the reference for everything else (tuning, images, probes).  That keeps
the charts independently usable and makes this file readable as "what the
scenario changes".

Placement rules that are *not* arbitrary:

* the AMF's N2 macvlan attaches to a NIC on the node the control plane runs on,
  so that half of the core is pinned to ``cores[].control_node`` and the NAD
  ``master`` comes from that node's facts;
* the UPF's N3 macvlan likewise attaches to a NIC on ``cores[].upf_node``.  That
  defaults to ``control_node`` -- co-locating the UPF with the radio is a choice
  the site makes, not something this renderer infers from the radio.
"""

from __future__ import annotations

from typing import Any

from ..addressing import AddressPlan, CorePlan, PairPlan
from ..errors import RenderError
from .credentials import SIM_UE_KEY, SIM_UE_OPC
from .gnb import mac_for

#: DNNs of the UE pools.  These are part of the 5G payload config, not of the
#: cluster, so they are constants here rather than user knobs.
DNN_DATA = "oai-1"
DNN_IMS = "ims"

#: Interfaces created inside the NFs by the Open5GS entrypoint.
UPF_DEV_DATA = "ogstun"
UPF_DEV_IMS = "ogstun2"


def render(plan: AddressPlan, core_plan: CorePlan) -> dict[str, Any]:
    """Values for one core release.

    The core is rendered from *all* the radios attached to it: the AMF and the
    UPF need a route to every radio's access subnet, and the served/announced
    S-NSSAI list is the union of what those radios announce.  This is what makes
    "two gNBs, one core" work -- the core is deployed once, not once per radio.
    """
    testbed = plan.testbed
    core = core_plan.core
    attached = plan.pairs_for_core(core.id)
    if not attached:
        raise RenderError(
            f"cores[{core.id}] has no gNB attached; attach one or remove the core"
        )

    primary = attached[0].pair.gnb
    radio = primary.radio
    slices = _union_slices(attached)

    # Routes are per PLANE, not per core: a radio may put N2 through the fabric
    # and keep N3 direct (or the reverse), and the AMF must only be given a
    # gateway for the paths that really use it.
    amf_routes = [
        {"dst": pair.n2_access_net, "gw": _addr_only(core_plan.mininet_n2_gw_ip)}
        for pair in attached
        if pair.uses_transport_n2
    ]
    upf_routes = [
        {"dst": pair.n3_access_net, "gw": _addr_only(core_plan.mininet_n3_gw_ip)}
        for pair in attached
        if pair.uses_transport_n3
    ]
    uses_transport = bool(amf_routes or upf_routes)

    if core.control_node is None:  # pragma: no cover - guarded by validation
        raise ValueError(
            f"cores[{core.id}].control_node is required to place the N2 macvlan"
        )
    if core.upf_node is None:  # pragma: no cover - defaults to control_node
        raise ValueError(f"cores[{core.id}].upf_node is required to place the N3 macvlan")

    core_ns = core.namespace
    amf_ip, amf_mask = _split(core_plan.amf_n2_ip)
    upf_ip, upf_mask = _split(core_plan.upf_n3_ip)

    # Placement comes from the config, never from the radio: the AMF's N2
    # macvlan must name a NIC of `control_node`, the UPF's N3 macvlan a NIC of
    # `upf_node`.  Both default to the same node, so a core that says nothing
    # but `control_node` is simply deployed in one place.
    node_selector_core = {"kubernetes.io/hostname": core.control_node}
    node_selector_upf = {"kubernetes.io/hostname": core.upf_node}

    # One NAD set for the whole core: if ANY attached radio still uses the
    # core's own L2 (a physical gNB, or a fabric path), that half must stay
    # reachable there.
    needs_core_l2 = any(not p.uses_pod_network for p in attached)

    multus: dict[str, Any] = {
        "mode": "mininet" if uses_transport else "direct",
        "amf": {
            # A NAD is only an ADDRESS on the site's L2.  When every attached
            # gNB reaches this half over the pod network (`n2n3: pod-net`),
            # there is nobody to serve on that L2 -- and keeping the NAD there
            # is actively harmful: it is the door any foreign host on the site's
            # switch can knock on (2026-12-09: two of them kept re-connecting
            # and raced the AMF into `Assertion 'gnb' failed`).
            "enabled": needs_core_l2,
            "name": "open5gs-amf-n2",
            "namespace": core_ns,
            "type": "macvlan",
            "master": testbed.cni_iface(core.control_node),
            "mode": "bridge",
            # Deterministic, like the gNB's NADs (render/gnb.py::mac_for): a
            # random MAC per pod sandbox would invalidate the radio's cached
            # entry for this static address on every core pod recreation.
            "mac": mac_for(amf_ip),
            "ipamType": "static",
            "ipAdd": amf_ip,
            "netmask": amf_mask,
            # Rendezvous for gNBs on the POD network (`n2n3: pod-net`). Empty
            # means no Service, and only core-L2 gNBs can be served.
            "serviceIp": core.n2_service_ip or "",
            "serviceName": "open5gs-amf-n2-svc",
        },
        "upf": {
            "enabled": needs_core_l2,
            "name": "open5gs-upf-n3",
            "namespace": core_ns,
            "type": "macvlan",
            "master": testbed.cni_iface(core.upf_node),
            "mode": "bridge",
            "mac": mac_for(upf_ip),
            "ipamType": "static",
            "ipAdd": upf_ip,
            "netmask": upf_mask,
            "serviceIp": core.n3_service_ip or "",
            "serviceName": "open5gs-upf-n3-svc",
        },
    }
    if uses_transport:
        # One route per attached radio that actually uses that plane: all of
        # them reach the core through the same pair of Mininet gateways.  An
        # empty list is meaningful -- it tells the chart this half has no
        # emulated path -- and renders as `routes: []`, i.e. no route.
        multus["mininetRoutes"] = {"amf": amf_routes, "upf": upf_routes}

    subscriber_job: dict[str, Any] = {
        # One entry per S-NSSAI the core serves; exactly one is the default.
        "slices": [
            {"sst": sst, "default_indicator": index == 0}
            for index, sst in enumerate(slices)
        ],
        # The provisioner Job is a pod like any other, and the chart's own default
        # pins it to a hostname that only exists on the original testbed.  Without
        # this the Job is unschedulable on every other
        # site, and because the core step waits for it (`--wait-for-jobs`) the
        # whole deploy hangs on a pod that can never start.
        "nodeSelector": dict(node_selector_core),
    }
    if core_plan.sim_ue_count:
        # The simulated fleet is provisioned by the SAME Job that creates the
        # subscribers, from the same derived block the UERANSIM values use.
        # Leaving the chart's own range in place would provision a second, unused
        # population -- and the simulators would fail to authenticate.
        subscriber_job["range"] = {
            "startImsi": core_plan.sim_ue_start_imsi,
            "count": core_plan.sim_ue_count,
            "key": SIM_UE_KEY,
            "opc": SIM_UE_OPC,
            "dnn": DNN_DATA,
        }

    return {
        "multus": multus,
        "subscriberJob": subscriber_job,
        "open5gs": {
            "mongodb": {"nodeSelector": dict(node_selector_core)},
            "amf": {
                "nodeSelector": dict(node_selector_core),
                "config": _amf_config(radio, slices),
            },
            "nrf": {
                "nodeSelector": dict(node_selector_core),
                "config": {
                    "servingList": [
                        {"plmn_id": {"mcc": radio.plmn.mcc, "mnc": radio.plmn.mnc}}
                    ]
                },
            },
            "nssf": {
                "nodeSelector": dict(node_selector_core),
                "config": {
                    "nsiList": [
                        {
                            "nrf": {"hostname": "", "port": 7777},
                            "sst": sst,
                            "sd": "0xffffff",
                        }
                        for sst in slices
                    ]
                },
            },
            "smf": {
                "nodeSelector": dict(node_selector_core),
                "config": {"subnetList": _smf_subnets(core_plan)},
            },
            "upf": {
                # Co-located with the primary radio: the N3 macvlan hangs off
                # its NIC.  Additional radios reach it over the underlay.
                "nodeSelector": dict(node_selector_upf),
                "config": {
                    # N3 is not dialled -- the SMF hands each radio the UPF's
                    # GTP-U address inside the PDU session, taken from whatever
                    # interface the UPF bound.  So unlike N2 there is nothing to
                    # pin: it just has to be an address the radios can reach.
                    "upf": {"gtpu": {"dev": "n3" if needs_core_l2 else "eth0"}},
                    # NOTE: `config.subnetList`, not `upf.subnetList` -- the
                    # chart reads the pools from inside `config`, so a top-level
                    # key is silently ignored.
                    "subnetList": _upf_subnets(core_plan),
                },
            },
            "webui": {
                "nodeSelector": dict(node_selector_core),
                "service": {"nodePort": core_plan.webui_nodeport},
            },
            # Every other NF is pinned with the AMF so a single node holds the
            # control plane (no cross-node service churn on a small cluster).
            "ausf": {"nodeSelector": dict(node_selector_core)},
            "bsf": {"nodeSelector": dict(node_selector_core)},
            "pcf": {"nodeSelector": dict(node_selector_core)},
            "udm": {"nodeSelector": dict(node_selector_core)},
            "udr": {"nodeSelector": dict(node_selector_core)},
            "scp": {"nodeSelector": dict(node_selector_core)},
        },
    }


def _union_slices(pairs: tuple[PairPlan, ...]) -> tuple[int, ...]:
    """Every S-NSSAI announced by the radios attached to this core, ordered."""
    out: list[int] = []
    for pair in pairs:
        for sst in pair.pair.gnb.radio.slices:
            if sst not in out:
                out.append(sst)
    return tuple(out)


def _amf_config(radio, slices: tuple[int, ...]) -> dict[str, Any]:
    plmn_id = {"mcc": radio.plmn.mcc, "mnc": radio.plmn.mnc}
    return {
        "guamiList": [
            {"plmn_id": dict(plmn_id), "amf_id": {"region": 2, "set": 1}}
        ],
        "taiList": [{"plmn_id": dict(plmn_id), "tac": [radio.tac]}],
        "plmnList": [
            {
                "plmn_id": dict(plmn_id),
                "s_nssai": [
                    {"sst": sst, "sd": "0xffffff"} for sst in slices
                ],
            }
        ],
    }


def _subnet(pool: str, dnn: str) -> dict[str, Any]:
    """Pool network -> the ``addr`` form the charts expect.

    The key is **addr**, not ``subnet``: the vendored charts render ``subnetList``
    entries verbatim into the SMF/UPF session pools (the reference values file
    even keeps a commented-out ``#- subnet:`` line as a reminder). Emitting
    ``subnet:`` yields a pool with no address, and the SMF then aborts in
    ``ogs_pfcp_ue_ip_free`` (assertion `subnet') the first time a UE releases a
    session -- a crash that looks like a core fault rather than a config typo.
    """
    network, prefix = pool.split("/")
    gateway = f"{network.rsplit('.', 1)[0]}.1/{prefix}"
    return {"addr": gateway, "dnn": dnn}


def _smf_subnets(core_plan: CorePlan) -> list[dict[str, Any]]:
    return [
        _subnet(core_plan.ue_pool_data, DNN_DATA),
        _subnet(core_plan.ue_pool_ims, DNN_IMS),
    ]


def _upf_subnets(core_plan: CorePlan) -> list[dict[str, Any]]:
    # One device per pool: the rendered UPF entrypoint emits a createDev block
    # per entry and exits if the device already exists, so entries must not
    # share a `dev`.
    out: list[dict[str, Any]] = []
    for pool, dnn, dev in (
        (core_plan.ue_pool_data, DNN_DATA, UPF_DEV_DATA),
        (core_plan.ue_pool_ims, DNN_IMS, UPF_DEV_IMS),
    ):
        entry = _subnet(pool, dnn)
        entry.update({"dev": dev, "createDev": True, "enableNAT": True})
        out.append(entry)
    return out


def _split(cidr: str) -> tuple[str, int]:
    """``172.21.6.94/22`` -> ``("172.21.6.94", 22)``."""
    address, prefix = cidr.split("/", 1)
    return address, int(prefix)


def _addr_only(cidr: str) -> str:
    return cidr.split("/", 1)[0]
