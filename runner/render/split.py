"""A CU/DU split OCUDU gNB: CU-CP, CU-UP and DU as three Deployments.

A ``split: cu-du`` entry is rendered by this module instead of
:mod:`runner.render.gnb`.  The difference is not cosmetic -- the functions live
in separate pods, possibly on separate nodes, so the interfaces that used to be
internal to one process become cluster traffic:

=========  ==================================  ==========================
interface  between                             transport here
=========  ==================================  ==========================
N2         CU-CP <-> AMF                       Multus NAD (as before)
N3         CU-UP <-> UPF                       Multus NAD (as before)
F1-C       DU -> CU-CP                         the CU-CP's ``-f1c`` Service
F1-U       DU <-> CU-UP                        the CU-UP's ``-f1u`` Service
E1         CU-UP -> CU-CP                      the CU-CP's ``-e1`` Service
E2         CU-CP/CU-UP/DU -> E2Term            the RIC's SCTP Service
=========  ==================================  ==========================

Design notes that are easy to get wrong twice:

* **The NADs move with the function that owns the plane, not with the gNB.**
  The N2 NAD is built on the CNI interface of the CU-CP's node and the N3 NAD on
  the CU-UP's, because each is attached to a pod that may sit on a different
  machine.  Building both from the DU's node (what the monolithic renderer does,
  correctly, because one pod holds everything) produces a NAD whose ``master``
  does not exist on the node that attaches it.

* **F1/E1 use Services, not NAD addresses.**  Nothing outside the gNB has to
  reach them, and a Service name survives a pod restart while a pod IP does not.
  Only the *initiating* side uses the name (getaddrinfo); the addresses each
  function advertises on the wire stay IPs.

* **The DU still has to advertise a real F1-U address.**  ``ext_addr: auto`` in
  the chart resolves through ``getsockname`` on a ``0.0.0.0``-bound socket, so
  it advertises ``0.0.0.0`` and the CU-UP has nowhere to send downlink.  The
  post-renderer substitutes the pod IP (see :mod:`runner.steps`); the values
  rendered here keep the ``auto`` token for that substitution to find.

* **O1 is not rendered for a split gNB yet.**  The upstream CU-CP/CU-UP charts
  ship no NETCONF server, no O1 adapter and no ``values-o1.yaml`` at all, and the
  adapter's per-function profiles are not part of this deployment's contract.
  E2 is configured on all three functions, which is what the RIC-side gates and
  the xApps consume.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import yaml

from ..addressing import AddressPlan, PairPlan
from ..errors import RenderError
from ..ocudu import OCUDU_COMPONENTS, image_tag_for
from .cell_overrides import apply_cell_overrides
from .gnb import (
    GNB_ID_BIT_LENGTH,
    HOST_LOG_PATH,
    _addr_only,
    _chart_values,
    _eal_args,
    nad,
    networks_annotation,
)

#: Image repositories inside ``cluster.registry``; the tag is derived from
#: each function's OCUDU source revision (see ``runner/ocudu.py``).
CU_CP_IMAGE = OCUDU_COMPONENTS["cu_cp"].repository
CU_UP_IMAGE = OCUDU_COMPONENTS["cu_up"].repository
DU_IMAGE = OCUDU_COMPONENTS["du"].repository

#: O1 NodePorts per function. 30830 belongs to the RIC's O1 mediator, so the
#: split functions start at 30832 (30831 is the monolithic gNB).
O1_NODEPORTS = {"cu_cp": 30832, "cu_up": 30833, "du": 30834}

#: VES collector defaults of the ONAP lab deployment (auth.method=noAuth, so
#: the credentials are unused but the adapter refuses to start without them).
VES_HOST = "dcae-ves-collector.onap.svc.cluster.local"
VES_PORT = 8080

#: Requests == limits for the two O1 sidecars. This is not about their needs --
#: it is what makes the pod QoS Guaranteed, which the kubelet requires before it
#: will hand the main container exclusive cores instead of the shared cpuset.
_SIDECAR_RESOURCES: dict[str, dict[str, str]] = {
    "requests": {"cpu": "500m", "memory": "512Mi"},
    "limits": {"cpu": "500m", "memory": "512Mi"},
}

#: Main-container CPU of the CU halves, on the radio host.
#:
#: Integer requests == limits keep the pod Guaranteed, which is what lets the
#: kubelet's static CPU manager hand the container *exclusive* cores instead of
#: the node's shared cpuset -- the same rule the DU relies on.  The charts'
#: defaults (1 CPU for the CU-CP, 2 for the CU-UP) were sized for a CU that is
#: not in the user-plane path: measured on this testbed at 300 Mbit/s of DL the
#: CU-UP alone burns ~1.2 cores of user+system time on the shared pool, so a
#: 2-CPU quota throttles it well before the ~800 Mbit/s the radio can carry.
#: ``nori_twin`` runs CU-CP, CU-UP and DU inside one 16-core exclusive cpuset;
#: this is that budget split per function on the same host (wk05 exposes 26
#: exclusive cores: PTP 2, DU 16, CU-UP 4, CU-CP 2, 2 spare).
_CU_RESOURCES: dict[str, dict[str, dict[str, str]]] = {
    "cu_cp": {
        "requests": {"cpu": "2", "memory": "4Gi"},
        "limits": {"cpu": "2", "memory": "4Gi"},
    },
    "cu_up": {
        "requests": {"cpu": "4", "memory": "4Gi"},
        "limits": {"cpu": "4", "memory": "4Gi"},
    },
}

#: SCTP/UDP ports of the three split Services (the charts' defaults, repeated
#: here because the config files have to name them).
F1C_PORT = 38472
F1U_PORT = 2152
F1U_BIND_PORT = 2151
E1_PORT = 38462


@dataclass(frozen=True)
class Component:
    """One function of a split gNB, and the objects that implement it."""

    role: str
    chart: str
    #: Helm release, Deployment and (with a suffix) Service name prefix.
    name: str
    config_file: str
    image: str
    log_file: str

    @property
    def deploy(self) -> str:
        return self.name

    @property
    def slug(self) -> str:
        """File-name spelling of the function: ``cu-cp``, ``cu-up``, ``du``."""
        return self.role.replace("_", "-")

    @property
    def values_path(self) -> str:
        return f"{self.slug}-values.yaml"

    @property
    def o1_path(self) -> str:
        """The O1 datastore (NRM XML) this function is managed from."""
        return f"{self.slug}-o1.xml"

    @property
    def profile(self) -> str:
        """Profile name shared by the O1 adapter and the netconf server."""
        return {"cu_cp": "cucp", "cu_up": "cuup", "du": "du"}[self.role]


def components(pair: PairPlan) -> tuple[Component, ...]:
    """The three functions of this gNB, in start order."""
    gnb = pair.pair.gnb
    return (
        Component(
            role="cu_cp",
            chart="ocudu-cu-cp",
            name=f"{gnb.id}-cu-cp",
            config_file="cu-cp-config.yml",
            image=CU_CP_IMAGE,
            log_file="/var/log/ocudu/cu_cp.log",
        ),
        Component(
            role="cu_up",
            chart="ocudu-cu-up",
            name=f"{gnb.id}-cu-up",
            config_file="cu-up-config.yml",
            image=CU_UP_IMAGE,
            log_file="/var/log/ocudu/cu_up.log",
        ),
        Component(
            role="du",
            chart="ocudu-du",
            name=f"{gnb.id}-du",
            config_file="du-config.yml",
            image=DU_IMAGE,
            log_file="/var/log/ocudu/du.log",
        ),
    )


def component(pair: PairPlan, role: str) -> Component:
    for entry in components(pair):
        if entry.role == role:
            return entry
    raise RenderError(f"unknown split component {role!r}")  # pragma: no cover


def service_dns(component_: Component, namespace: str, suffix: str) -> str:
    """``<release>-<suffix>.<ns>.svc.cluster.local`` -- the chart's naming."""
    return f"{component_.name}-{suffix}.{namespace}.svc.cluster.local"


def artifacts(
    plan: AddressPlan,
    pair: PairPlan,
    *,
    e2term_addr: str | None = None,
    e2term_port: str | None = None,
) -> dict[str, Any]:
    """Every file a split gNB needs, keyed by its path in the output tree."""
    gnb = pair.pair.gnb
    base = f"gnb/{gnb.id}"
    rendered: dict[str, Any] = {
        f"{base}/nads.yaml": render_nads(plan, pair),
    }
    for entry in components(pair):
        rendered[f"{base}/{entry.values_path}"] = render_component(
            plan,
            pair,
            entry,
            e2term_addr=e2term_addr,
            e2term_port=e2term_port,
        )
        # Also written as its own file: it is the datastore the netconf-server
        # loads, and diffing it between renders is how a datastore change is
        # reviewed. The values above carry the same XML to the chart.
        rendered[f"{base}/{entry.o1_path}"] = nrm_config(
            pair,
            entry,
            e2term_addr=e2term_addr,
            e2term_port=e2term_port,
        )
    return rendered


def render_component(
    plan: AddressPlan,
    pair: PairPlan,
    entry: Component,
    *,
    e2term_addr: str | None = None,
    e2term_port: str | None = None,
) -> dict[str, Any]:
    testbed = plan.testbed
    gnb = pair.pair.gnb
    radio = gnb.radio
    namespace = gnb.namespace

    values: dict[str, Any] = {
        "image": _image(plan, gnb, entry),
        # Without this the chart's fullname is `<release>-<chart>` and every
        # Service and Deployment carries the chart name a second time
        # (`gnb1-cu-cp-ocudu-cu-cp-f1c`), which the F1/E1 config would have to
        # spell out -- and which the 63-character truncation can silently cut.
        "fullnameOverride": entry.name,
        "nodeSelector": {
            "kubernetes.io/hostname": _node_for(gnb, entry.role)
        },
        # Every OCUDU binary in our images carries the file capabilities
        # `cap_ipc_lock,cap_sys_nice,cap_perfmon=ep`, and an `execve` of a file
        # whose capabilities are not all in the container's bounding set fails
        # with EPERM. The charts add only SYS_NICE (plus IPC_LOCK on the DU), so
        # the process died as `stdbuf: failed to run command 'ocucp':
        # Operation not permitted` (exit 126) before it printed a line. The
        # monolithic chart adds all three, which is why only the split broke.
        # `capabilities.add` is a list, so it replaces the chart's list: spell
        # out all three rather than relying on a merge.
        "securityContext": {
            "capabilities": {"add": ["SYS_NICE", "IPC_LOCK", "PERFMON"]}
        },
        "persistence": {"hostPath": {"path": _log_path(pair, entry)}},
    }

    if entry.role != "du":
        # The CU halves write only their own log, and their node has no
        # `/mnt/debugging-logs` (that directory belongs to the radio host).  A
        # DirectoryOrCreate hostPath there is created root-owned, while the
        # charts run the process as UID 1000 -- the entrypoint then dies with
        # "cp: cannot create regular file '/var/log/ocudu/cu-cp-config.yml':
        # Permission denied".  An emptyDir is writable and keeps the log for the
        # life of the pod, which is all a CU half needs.
        values["persistence"] = {"enabled": False}

    if entry.role in _CU_RESOURCES:
        # The CU halves are in the user-plane path whenever the PDU session
        # exists, so they get the same treatment as the DU: a whole number of
        # exclusive cores on the radio host instead of a fraction of the shared
        # pool.  Without this the entry falls back to the chart's 1/2-CPU
        # defaults and `ocucp`/`ocuup` are throttled by their own cgroup quota.
        values["resources"] = _CU_RESOURCES[entry.role]

    if entry.role == "cu_cp":
        values["config"] = {
            entry.config_file: _dump(_cu_cp_config(pair, e2term_addr, e2term_port))
        }
        values["podAnnotations"] = {
            "k8s.v1.cni.cncf.io/networks": networks_annotation(namespace, ("n2",))
        }
        # The chart ships the E1 Service disabled; without it the CU-UP's
        # `e1ap.gateways[].addrs` name does not resolve and the CU-UP dials
        # nothing (silently -- the SCTP client retries below the app's log
        # level).  F1-C is on by default and N2 arrives over its NAD.
        values["e1Service"] = {"enabled": True}
    elif entry.role == "cu_up":
        values["config"] = {
            entry.config_file: _dump(
                _cu_up_config(pair, entry, e2term_addr, e2term_port)
            )
        }
        values["podAnnotations"] = {
            "k8s.v1.cni.cncf.io/networks": networks_annotation(namespace, ("n3",))
        }
        # N3 rides the Multus NAD, exactly as in the monolithic pod.  Leaving the
        # chart's default ClusterIP Service enabled would add a second, unused
        # path to the same port and make "which address did the UPF reach?"
        # ambiguous when debugging.
        values["n3Service"] = {"enabled": False}
        values["f1uService"] = {"port": F1U_PORT, "targetPort": F1U_BIND_PORT}
    else:
        values["config"] = {
            entry.config_file: _dump(_du_config(pair, e2term_addr, e2term_port))
        }
        # The DU owns the radio: the VF, the hugepages and the CPU budget are
        # the monolithic chart's radio profile, reused verbatim so a split cell
        # and a monolithic cell are sized the same.
        chart = _chart_values()
        for key in ("resources", "securityContext", "podSecurityContext"):
            if chart.get(key):
                values[key] = chart[key]
        values["sriovConfig"] = {
            "enabled": True,
            "extendedResourceName": radio.sriov_resource,
        }
        values["network"] = {"hostNetwork": False}
        if not radio.vf_pci:  # pragma: no cover - guarded by config validation
            raise RenderError(f"gnbs[{gnb.id}].radio.vf_pci is required")

    # O1 is native to the split charts since 3.15: the sidecars, the datastore
    # ConfigMap and the NETCONF credentials all come from these values, so what
    # the post-renderer does is limited to the entrypoint, the DU slice list and
    # the headless F1-C/E1 Services.
    values["configmap"] = {
        "entrypoint": {"nameOverride": f"{entry.name}-entrypoint"}
    }
    values["o1"] = {
        "enable_ocudu_o1": True,
        "log_level": "INFO",
        "netconfServer": {
            "service": {"nodePort": O1_NODEPORTS[entry.role]},
            "ssh": {
                "username": "netconf",
                "passwordSecret": "ocudu-netconf-auth",
                "hostKeySecret": f"{entry.name}-netconf-hostkey",
            },
            # No StorageClass on the lab clusters; the host key Secret above is
            # what has to survive a pod recreation.
            "persistence": {"enabled": False},
            "image": {
                "repository": f"{testbed.cluster.registry}/{OCUDU_COMPONENTS['netconf'].repository}",
                "tag": image_tag_for(gnb.ocudu.sources["netconf"]),
                "pullPolicy": "IfNotPresent",
            },
            # Requests must equal limits on *every* container, or the pod is
            # Burstable and the kubelet's static CPU manager hands it the shared
            # cpuset instead of exclusive cores: the DU entrypoint then aborts
            # with "Cgroup CPU set '6-31' has 26 CPUs; expected 16 exclusive
            # CPUs". The monolithic values set the same pair for the same reason.
            "resources": _SIDECAR_RESOURCES,
        },
        "o1Adapter": {
            "image": {
                "repository": f"{testbed.cluster.registry}/{OCUDU_COMPONENTS['o1_adapter'].repository}",
                "tag": image_tag_for(gnb.ocudu.sources["o1_adapter"]),
                "pullPolicy": "IfNotPresent",
            },
            "resources": _SIDECAR_RESOURCES,
        },
        "ves": {
            "host": VES_HOST,
            "port": VES_PORT,
            "username": "sample1",
            "password": "sample1",
            "scheme": "http",
        },
    }
    values["o1Config"] = {
        "o1-config.xml": nrm_config(
            pair, entry, e2term_addr=e2term_addr, e2term_port=e2term_port
        )
    }
    return values


def render_nads(plan: AddressPlan, pair: PairPlan) -> list[dict[str, Any]]:
    """N2 on the CU-CP's node, N3 on the CU-UP's node.

    Same objects the monolithic renderer produces, with ``master`` taken from
    the node that will attach them -- see the module docstring.
    """
    testbed = plan.testbed
    gnb = pair.pair.gnb
    namespace = gnb.namespace

    n2_master = testbed.cni_iface(gnb.cu_cp_node or gnb.node)
    n3_master = testbed.cni_iface(gnb.cu_up_node or gnb.node)

    if pair.uses_transport_n2:
        n2 = nad(
            name="ocudu-gnb-n2",
            namespace=namespace,
            master=n2_master,
            address=pair.gnb_access_n2_ip,
            routes=[
                {"dst": pair.n2_block, "gw": pair.gnb_access_n2_gw},
                {"dst": "172.21.0.0/16", "gw": pair.gnb_access_n2_gw},
            ],
        )
    else:
        n2 = nad(
            name="ocudu-gnb-n2",
            namespace=namespace,
            master=n2_master,
            address=pair.gnb_direct_n2_ip,
        )

    if pair.uses_transport_n3:
        n3 = nad(
            name="ocudu-gnb-n3",
            namespace=namespace,
            master=n3_master,
            address=pair.gnb_access_n3_ip,
            routes=[{"dst": pair.n3_block, "gw": pair.gnb_access_n3_gw}],
        )
    else:
        n3 = nad(
            name="ocudu-gnb-n3",
            namespace=namespace,
            master=n3_master,
            address=pair.gnb_direct_n3_ip,
        )

    return [n2, n3]


# --------------------------------------------------------------------------- //# O1 datastore (NRM XML) per function
# --------------------------------------------------------------------------- #

#: Which NRM class holds each function's datastore.
NRM_CLASSES = {
    "cu_cp": "GNBCUCPFunction",
    "cu_up": "GNBCUUPFunction",
    "du": "GNBDUFunction",
}

#: O-RAN endpoint containers each split function needs, with the address of the
#: peer it dials.  `{"cu_cp": ...}` is replaced by the CU-CP's Service DNS name.
#: Without these the generated config falls back to the app defaults, which are
#: loopback addresses -- a CU-CP that binds 127.0.10.1 accepts nothing.
NRM_ENDPOINTS = {
    "cu_cp": (
        ("EP_E1", "e1-1", None, None),
        ("EP_F1C", "f1c-1", None, None),
    ),
    "cu_up": (
        ("EP_E1", "e1-1", "e1", None),
        ("EP_F1U", "f1u-1", None, F1U_BIND_PORT),
    ),
    "du": (
        ("EP_F1C", "f1c-1", "f1c", None),
        ("EP_F1U", "f1u-1", None, None),
    ),
}


def nrm_config(
    pair: PairPlan,
    entry: Component,
    *,
    e2term_addr: str | None = None,
    e2term_port: str | None = None,
) -> str:
    """The O1 datastore of one function, as NRM XML.

    Built from the wrapper's own ``o1Config`` -- the datastore the monolithic
    gNB runs on today -- by keeping only this function's class and adding the
    endpoints a split introduces (F1, E1).  Reusing that file keeps the cell,
    OFH, HAL and slice policy identical between the two deployment modes
    instead of restating ~500 lines of NRM XML here.

    Every leaf that is patched is counted: a regex that stops matching after a
    chart change must fail loudly, not deploy a gNB with the reference identity.
    """
    gnb = pair.pair.gnb
    radio = gnb.radio
    template = ((_chart_values().get("o1Config") or {}).get("o1-config.xml"))
    if not isinstance(template, str):  # pragma: no cover - repo layout guard
        raise RenderError(
            "ran-helm-charts/ocudu-gnb/values.yaml: o1Config['o1-config.xml'] is "
            "missing; the split datastores are derived from it"
        )

    tag = NRM_CLASSES[entry.role]
    block = _function_block(template, tag)

    substitutions: list[tuple[str, str, str]] = [
        (r"<gNBId>\d+</gNBId>", f"<gNBId>{radio.gnb_id}</gNBId>", "gNBId"),
        (
            r"<gNBIdLength>\d+</gNBIdLength>",
            f"<gNBIdLength>{GNB_ID_BIT_LENGTH}</gNBIdLength>",
            "gNBIdLength",
        ),
        (r"<mcc>\d{3}</mcc>", f"<mcc>{radio.plmn.mcc}</mcc>", "MCC"),
        (r"<mnc>\d{2,3}</mnc>", f"<mnc>{radio.plmn.mnc}</mnc>", "MNC"),
        (r"<nRPCI>\d+</nRPCI>", f"<nRPCI>{radio.pci}</nRPCI>", "NR PCI"),
        (r"<nRTAC>\d+</nRTAC>", f"<nRTAC>{radio.tac}</nRTAC>", "NR TAC"),
        (r"<tac>\d{4}</tac>", f"<tac>{radio.tac:04x}</tac>", "TAI TAC"),
        # Only the AMF endpoint is numeric; the F1/E1 peers are Service names
        # and are added below, after this substitution has run.
        (
            r"<remoteAddress>[\d.]+</remoteAddress>",
            f"<remoteAddress>{pair.amf_target}</remoteAddress>",
            "AMF address",
        ),
        (
            r"<network_interface>[^<]*</network_interface>",
            f"<network_interface>{radio.vf_pci}</network_interface>",
            "OFH device",
        ),
        (
            r"(<eal_args>[^<]*?-a )([^ <]+)",
            r"\g<1>" + str(radio.vf_pci),
            "OFH EAL args",
        ),
    ]
    if radio.ru_mac:
        substitutions.append(
            (
                r"<ru_mac_addr>[^<]*</ru_mac_addr>",
                f"<ru_mac_addr>{radio.ru_mac}</ru_mac_addr>",
                "OFH RU MAC",
            )
        )

    # The cell centre lives on the DU only (the CU halves have no cell), so
    # these patterns simply match zero times in their blocks.  TDD uses one
    # ARFCN for both directions, as the chart's datastore does.
    if radio.dl_arfcn is not None:
        substitutions.append(
            (
                r"<arfcnDL>\d+</arfcnDL>",
                f"<arfcnDL>{radio.dl_arfcn}</arfcnDL>",
                "DL ARFCN",
            )
        )
        substitutions.append(
            (
                r"<arfcnUL>\d+</arfcnUL>",
                f"<arfcnUL>{radio.dl_arfcn}</arfcnUL>",
                "UL ARFCN",
            )
        )
    if radio.band is not None:
        substitutions.append(
            (r"<band>\d+</band>", f"<band>{radio.band}</band>", "band")
        )

    for pattern, replacement, label in substitutions:
        block, count = re.subn(pattern, replacement, block)
        expected = len(re.findall(pattern, _function_block(template, tag)))
        if count != expected:  # pragma: no cover - defensive
            raise RenderError(
                f"{entry.role}: patching the O1 datastore ({label}) replaced "
                f"{count} of {expected} occurrences"
            )

    # Slices: the wrapper's datastore advertises SST 1/2/3.  A site that serves
    # a different set has to drop the extra RRMPolicyRatio members, or the
    # CU-CP advertises slices the DU does not schedule.
    block = _filter_slices(block, radio.slices)

    # The CU-CP's TAC lives in the OCUDU `nRTAC` extension, and the adapter's
    # forward path (`seed_cucp._overlay_tracking_area`) fills
    # `cu_cp.amf.supported_tracking_areas[].tac` from it. The reference
    # datastore does not carry the leaf, so without this the adapter falls back
    # to its seed default of 7 while the DU broadcasts the site TAC -- and the
    # AMF then rejects NG Setup with "unknown-PLMN-or-SNPN" / "Cannot find
    # Served TAI", after which the CU-CP stops retrying ("misconfiguration").
    if entry.role == "cu_cp" and "<nRTAC>" not in block:
        opened = re.search(
            r"<ocudu_gnbcucpfunction_extensions[^>]*>", block
        )
        if opened is None:  # pragma: no cover - defensive
            raise RenderError(
                "cu_cp: no ocudu_gnbcucpfunction_extensions container to carry "
                "nRTAC"
            )
        indent = " " * (opened.start() - block.rfind("\n", 0, opened.start()))
        insertion = (
            f"{opened.group(0)}\n{indent}  <nRTAC>{radio.tac}</nRTAC>"
        )
        block = block.replace(opened.group(0), insertion, 1)

    extra = "".join(
        _nrm_endpoint(class_name, endpoint_id, peer_suffix, bind_port, pair, gnb)
        for class_name, endpoint_id, peer_suffix, bind_port in NRM_ENDPOINTS[
            entry.role
        ]
    )
    closing = f"</{tag}>"
    if closing not in block:  # pragma: no cover - defensive
        raise RenderError(f"{entry.role}: no {closing} in the O1 datastore")
    block = block.replace(closing, extra + "  " + closing, 1)

    if entry.role != "du":
        # The CU datastores in the wrapper's O1 config have no log or
        # remote-control extension (one monolithic process reads them from the
        # DU side), and the adapter's trailer would then render `log:` and
        # `remote_control:` as empty keys.  Each split function needs its own:
        # the adapter talks to it over the remote-control WS port, and a
        # function without a log file is only visible on stdout.
        block = _add_cu_extensions(block, entry)

    block = _rewrite_e2(block, entry, e2term_addr, e2term_port)

    # The scenario's own OCUDU parameters (``gnbs[].ocudu.config``).  Only the
    # DU carries a cell, so only its datastore has the containers to write into.
    if entry.role == "du":
        block = apply_cell_overrides(
            block,
            gnb.ocudu.config if gnb.ocudu else None,
            where=f"{gnb.id}.du O1 datastore",
        )

    return (
        '<ManagedElement xmlns="urn:3gpp:sa5:_3gpp-common-managed-element">\n'
        f"  <id>ran1-{entry.slug}</id>\n"
        "  <attributes>\n"
        "    <priorityLabel>1</priorityLabel>\n"
        "  </attributes>\n\n"
        f"  {block}\n"
        "</ManagedElement>\n"
    )


def _add_cu_extensions(block: str, entry: Component) -> str:
    """Add the log + remote-control extensions to a CU datastore.

    Both live inside the function's own extension container, next to the metrics
    one that is already there.
    """
    ext_tag = (
        "ocudu_gnbcucpfunction_extensions"
        if entry.role == "cu_cp"
        else "ocudu_gnbcuupfunction_extensions"
    )
    log_file = (
        "/var/log/ocudu/cu_cp.log"
        if entry.role == "cu_cp"
        else "/var/log/ocudu/cu_up.log"
    )
    # CU-CP stays at INFO: its log is small, and the N2 attach lines
    # ("Connected to AMF. Supported PLMNs") plus the RRC outcome lines are
    # logged at INFO.  CU-UP runs at WARNING: its INFO channels log every
    # PDCP/GTP-U PDU and wrote GBs per day; E1AP stays at INFO because
    # verify-userplane.sh rebuilds the live PDU sessions from the
    # BearerContextSetupRequest/ReleaseComplete lines.
    log_levels = (
        "\n        <all_level>info</all_level>"
        if entry.role == "cu_cp"
        else (
            "\n        <all_level>warning</all_level>"
            "\n        <e1ap_level>info</e1ap_level>"
        )
    )
    additions = (
        "\n\n      <!-- Same shape the monolithic datastore uses; each split"
        "\n           function needs its own log file and its own remote-control"
        "\n           endpoint (the O1 adapter talks to it over that WS port). -->"
        "\n      <ocudu_log_extensions>"
        f"\n        <filename>{log_file}</filename>"
        + log_levels
        + "\n      </ocudu_log_extensions>"
        "\n\n      <ocudu_remote_control_extensions>"
        "\n        <enabled>true</enabled>"
        "\n        <bind_addr>0.0.0.0</bind_addr>"
        "\n        <port>8001</port>"
        "\n      </ocudu_remote_control_extensions>"
        "\n    "
    )

    closing = f"</{ext_tag}>"
    if closing in block:
        return block.replace(closing, additions + closing, 1)

    # The CU-UP function carries no extension container of its own in the
    # reference datastore; create one so the trailer has something to read.
    func_tag = "GNBCUCPFunction" if entry.role == "cu_cp" else "GNBCUUPFunction"
    func_closing = f"</{func_tag}>"
    if func_closing not in block:  # pragma: no cover - repo layout guard
        raise RenderError(f"{entry.role}: no {func_closing} in the O1 datastore")
    container = (
        f"\n\n    <{ext_tag} "
        f'xmlns="urn:ocudu-{func_tag[0].lower()}{func_tag[1:].replace("Function", "function")}-extension:1.0">'
        + additions
        + f"\n    </{ext_tag}>"
    )
    return block.replace(func_closing, container + "\n  " + func_closing, 1)


def _rewrite_e2(
    block: str,
    entry: Component,
    e2term_addr: str | None,
    e2term_port: str | None,
) -> str:
    """Give this function its own ``ocudu_e2_extensions`` container.

    Every split function is a separate E2 node (gNB-CU-CP, gNB-CU-UP, gNB-DU),
    and the RIC connection leaves (addrs/port/bind_addrs) are per function when
    the datastores are separate: the YANG `when` that keeps them on the CU-CP
    only applies inside ONE datastore, which is the monolithic case.

    CCC is served by the DU agent only, so the flag is set there and left off on
    the CU halves (their agents reject it).
    """
    ext_tag, enable_key = {
        "cu_cp": ("ocudu_gnbcucpfunction_extensions", "enable_cu_cp_e2"),
        "cu_up": ("ocudu_gnbcuupfunction_extensions", "enable_cu_up_e2"),
        "du": ("ocudu_gnbdufunction_extensions", "enable_du_e2"),
    }[entry.role]

    # The wrapper's datastore has the combined-gNB shape (leaves on CU-CP only).
    block = re.sub(
        r"(?s)\s*<ocudu_e2_extensions>.*?</ocudu_e2_extensions>", "", block
    )

    fallback_addr, fallback_port = _fallback_e2()
    addr = e2term_addr or fallback_addr
    port = e2term_port or fallback_port

    container = (
        "      <ocudu_e2_extensions>\n"
        f"        <{enable_key}>true</{enable_key}>\n"
        f"        <addrs>{addr}</addrs>\n"
        f"        <port>{port}</port>\n"
        "        <bind_addrs>0.0.0.0</bind_addrs>\n"
        "        <e2sm_kpm_enabled>true</e2sm_kpm_enabled>\n"
        "        <e2sm_rc_enabled>false</e2sm_rc_enabled>\n"
        + (
            "        <e2sm_ccc_enabled>true</e2sm_ccc_enabled>\n"
            if entry.role == "du"
            else ""
        )
        + "      </ocudu_e2_extensions>\n"
    )
    closing = f"</{ext_tag}>"
    if closing not in block:  # pragma: no cover - repo layout guard
        raise RenderError(f"{entry.role}: no {closing} in the O1 datastore")
    return block.replace(closing, container + "    " + closing, 1)


def _function_block(xml: str, tag: str) -> str:
    """The `<GNBxxFunction>...</GNBxxFunction>` element, whitespace-trimmed."""
    start = xml.find(f"<{tag} ")
    if start < 0:  # pragma: no cover - repo layout guard
        raise RenderError(f"the O1 datastore has no <{tag}> element")
    end = xml.find(f"</{tag}>", start)
    if end < 0:  # pragma: no cover - repo layout guard
        raise RenderError(f"the O1 datastore has no </{tag}>")
    return xml[start : end + len(f"</{tag}>")].strip()


def _filter_slices(block: str, slices: tuple[int, ...]) -> str:
    """Drop RRMPolicyRatio members for S-NSSAIs this site does not serve."""

    def _keep(match: re.Match[str]) -> str:
        return match.group(0) if int(match.group(2)) in slices else ""

    # Each member is <mcc/><mnc/><sd/><sst/>, inside rRMPolicyMemberList.
    return re.sub(
        r"(?s)<((?:[\w]+:)?rRMPolicyMemberList)>\s*"
        r"<mcc>[^<]*</mcc>\s*<mnc>[^<]*</mnc>\s*<sd>[^<]*</sd>\s*"
        r"<sst>(\d+)</sst>\s*</\1>\s*",
        _keep,
        block,
    )


def _nrm_endpoint(
    class_name: str,
    endpoint_id: str,
    peer_suffix: str | None,
    bind_port: int | None,
    pair: PairPlan,
    gnb: Any,
) -> str:
    """One `<EP_*>` element.

    Bind addresses are `0.0.0.0`: the endpoints that need a specific interface
    (N2 on the NAD, F1-U on the pod network) must not be pinned to one address
    in a file that is also the SMO's view of the device.  A peer suffix becomes
    the CU-CP's Service name -- the config is generated inside the cluster, so
    DNS is the stable name for a pod that may be rescheduled.
    """
    remote = ""
    if peer_suffix:
        cu_cp = component(pair, "cu_cp")
        remote = (
            "\n      <remoteAddress>"
            f"{service_dns(cu_cp, gnb.namespace, peer_suffix)}"
            "</remoteAddress>"
        )
    extensions = ""
    if bind_port:
        extensions = (
            "\n      <ocudu_ep_f1u_extensions "
            'xmlns="urn:ocudu-gnbcuupfunction-extension:1.0">'
            f"\n        <bind_port>{bind_port}</bind_port>"
            "\n      </ocudu_ep_f1u_extensions>"
        )
    return (
        f"\n\n  <{class_name} xmlns=\"urn:3gpp:sa5:_3gpp-nr-nrm-ep\">"
        f"\n    <id>{endpoint_id}</id>"
        "\n    <attributes>"
        "\n      <localAddress>"
        "\n        <ipAddress>0.0.0.0</ipAddress>"
        "\n        <vlanId>0</vlanId>"
        "\n      </localAddress>"
        f"{remote}{extensions}"
        "\n    </attributes>"
        f"\n  </{class_name}>"
    )


# --------------------------------------------------------------------------- ## per-function configs
# --------------------------------------------------------------------------- //


def _cu_cp_config(
    pair: PairPlan, e2term_addr: str | None, e2term_port: str | None
) -> dict[str, Any]:
    radio = pair.pair.gnb.radio
    config: dict[str, Any] = {
        "cu_cp": {
            "amf": {
                "addrs": [pair.amf_target],
                # 0.0.0.0 so the kernel picks the NAD interface: the AMF dials
                # the NAD address, so binding the pod IP breaks the SCTP
                # association exactly as it does for the monolithic gNB.
                "bind_addrs": ["0.0.0.0"],
                "supported_tracking_areas": [
                    {
                        "tac": radio.tac,
                        "plmn_list": [
                            {
                                "plmn": radio.plmn.digits,
                                "tai_slice_support_list": [
                                    {"sst": sst} for sst in radio.slices
                                ],
                            }
                        ],
                    }
                ],
            },
            "e1ap": {"bind_addrs": ["0.0.0.0"]},
            "f1ap": {"bind_addrs": ["0.0.0.0"]},
        }
    }
    config["e2"] = _e2_block(
        "enable_cu_cp_e2", e2term_addr, e2term_port
    )
    config["log"] = {"filename": "/var/log/ocudu/cu_cp.log", "all_level": "warning"}
    return config


def _cu_up_config(
    pair: PairPlan,
    entry: Component,
    e2term_addr: str | None,
    e2term_port: str | None,
) -> dict[str, Any]:
    gnb = pair.pair.gnb
    radio = gnb.radio
    cu_cp = component(pair, "cu_cp")
    config: dict[str, Any] = {
        "cu_up": {
            "plmn_list": [radio.plmn.digits],
            "e1ap": {
                "addrs": [service_dns(cu_cp, gnb.namespace, "e1")],
                "bind_addrs": ["0.0.0.0"],
            },
            "ngu": {
                "socket": [
                    {
                        "bind_addr": "0.0.0.0",
                        # Known at render time because N3 is a NAD with a static
                        # address on this very pod: no runtime substitution.
                        "ext_addr": _n3_address(pair),
                    }
                ]
            },
            # F1-U and N3 both want 2152 in the pod; the chart's Service maps
            # 2152 -> 2151 so the DU's uplink and the UPF's downlink can coexist
            # on one pod IP.  The bind port must match that targetPort.  The
            # advertised address is the pod IP, substituted at start-up by the
            # post-renderer: `auto` here would resolve to the 0.0.0.0 bind
            # address and black-hole the DU's uplink.
            "f1u": {
                "bind_port": F1U_BIND_PORT,
                "socket": [{"bind_addr": "0.0.0.0", "ext_addr": "auto"}],
            },
        }
    }
    config["e2"] = _e2_block("enable_cu_up_e2", e2term_addr, e2term_port)
    config["log"] = {"filename": "/var/log/ocudu/cu_up.log", "all_level": "warning"}
    return config


def _du_config(
    pair: PairPlan, e2term_addr: str | None, e2term_port: str | None
) -> dict[str, Any]:
    """The radio half: the monolithic chart's radio config, minus the CU.

    Taken from the chart's own ``config.gnb-config.yml`` rather than restated,
    so cell/OFH tuning (bandwidth, PRACH, fronthaul timers, CPU affinities) has
    exactly one source for both deployment modes.
    """
    gnb = pair.pair.gnb
    radio = gnb.radio
    cu_cp = component(pair, "cu_cp")

    chart_config = (_chart_values().get("config") or {}).get("gnb-config.yml")
    if not isinstance(chart_config, str):  # pragma: no cover - repo layout guard
        raise RenderError(
            "ran-helm-charts/ocudu-gnb/values.yaml: config['gnb-config.yml'] is "
            "missing; the split DU config is derived from it"
        )
    config = yaml.safe_load(chart_config)
    if not isinstance(config, dict):  # pragma: no cover - defensive
        raise RenderError("config['gnb-config.yml'] is not a mapping")

    # Everything that belonged to the central unit moves out of this file.
    for key in ("cu_cp", "cu_up", "gnb_id", "gnb_id_bit_length"):
        config.pop(key, None)

    config["f1ap"] = {
        "addrs": [service_dns(cu_cp, gnb.namespace, "f1c")],
        "bind_addrs": ["0.0.0.0"],
    }
    config["f1u"] = {
        "socket": [
            {
                "bind_addr": "0.0.0.0",
                # Substituted with the pod IP by the split post-renderer: `auto`
                # would advertise 0.0.0.0 through getsockname and the CU-UP
                # would have no downlink endpoint.
                "ext_addr": "auto",
            }
        ]
    }
    config["e2"] = _e2_block("enable_du_e2", e2term_addr, e2term_port)
    config["log"] = {"filename": "/var/log/ocudu/du.log", "all_level": "warning"}

    # Metrics and PCAPs are per-function in OCUDU: the DU has no NGAP and no
    # CU layers, so the monolithic block's keys for them would describe
    # something this process does not have.
    metrics = config.get("metrics") or {}
    for key in ("layers", "periodicity"):
        metrics.pop(key, None)
    if metrics:
        config["metrics"] = metrics
    else:
        config.pop("metrics", None)
    pcap = config.get("pcap") or {}
    for key in [name for name in pcap if name.startswith("ngap_")]:
        pcap.pop(key)
    if pcap.get("mac_filename"):
        pcap["mac_filename"] = "/var/log/ocudu/du_mac.pcap"
    if pcap:
        config["pcap"] = pcap

    # Radio identity and hardware, from the entry rather than from the chart.
    cell = config.get("cell_cfg") or {}
    cell["pci"] = radio.pci
    cell["plmn"] = radio.plmn.digits
    cell["tac"] = radio.tac
    # Cell centre: the chart carries one ARFCN/band, so a site that tunes
    # elsewhere must override both leaves here as well as in the O1 datastore.
    if radio.dl_arfcn is not None:
        cell["dl_arfcn"] = radio.dl_arfcn
    if radio.band is not None:
        cell["band"] = radio.band
    if cell.get("slicing"):
        served = [
            entry
            for entry in cell["slicing"]
            if isinstance(entry, dict) and entry.get("sst") in radio.slices
        ]
        if served:
            cell["slicing"] = served
        else:
            cell.pop("slicing")
    config["cell_cfg"] = cell

    hal = config.get("hal") or {}
    hal["eal_args"] = _eal_args(radio.vf_pci or "")
    config["hal"] = hal

    for ofh_cell in (config.get("ru_ofh") or {}).get("cells") or []:
        if not isinstance(ofh_cell, dict):
            continue
        ofh_cell["network_interface"] = radio.vf_pci
        if radio.ru_mac:
            ofh_cell["ru_mac_addr"] = radio.ru_mac

    # The DU is the one function whose peer is named by the *other* half of F1:
    # it needs the CU-UP's F1-U endpoint for uplink GTP-U.  The chart's Service
    # maps 2152 -> the CU-UP's bind port, so the peer port stays the GTP-U
    # default and only the address is stated.
    return config


def _fallback_e2() -> tuple[str, str]:
    """RIC endpoint baked into the wrapper chart's non-O1 config."""
    chart_config = (_chart_values().get("config") or {}).get("gnb-config.yml") or ""
    parsed = yaml.safe_load(chart_config) if chart_config else None
    if isinstance(parsed, dict) and isinstance(parsed.get("e2"), dict):
        e2 = parsed["e2"]
        addrs = e2.get("addrs")
        addr = addrs[0] if isinstance(addrs, list) and addrs else e2.get("addr")
        if addr:
            return str(addr), str(e2.get("port", 36421))
    return "127.0.0.1", "36421"


def _e2_block(
    enable_key: str, addr: str | None, port: str | None
) -> dict[str, Any]:
    """The E2 agent of one function.

    Every split function is its own E2 node at the RIC (gNB-DU, gNB-CU-CP,
    gNB-CU-UP), so each needs the block -- unlike the monolithic gNB, where one
    block enables three agents inside one process.
    """
    fallback_addr, fallback_port = _fallback_e2()
    return {
        enable_key: True,
        "addrs": [addr or fallback_addr],
        "port": int(port or fallback_port),
        "bind_addrs": ["0.0.0.0"],
        "e2sm_kpm_enabled": True,
        "e2sm_rc_enabled": False,
        "e2sm_ccc_enabled": True,
    }


# --------------------------------------------------------------------------- //
# helpers
# --------------------------------------------------------------------------- //


def _dump(config: dict[str, Any]) -> str:
    """Render one config file.  Ordered, block style, no anchors."""
    return yaml.safe_dump(config, sort_keys=False, default_flow_style=False)


def _node_for(gnb: Any, role: str) -> str:
    return {
        "cu_cp": gnb.cu_cp_node,
        "cu_up": gnb.cu_up_node,
        "du": gnb.node,
    }[role] or gnb.node


def _log_path(pair: PairPlan, entry: Component) -> str:
    """One directory per function, so three logs never share a file."""
    gnb = pair.pair.gnb
    if pair.ordinal == 1 and entry.role == "du":
        # Keep the first radio's DU log where the existing tooling looks for a
        # single-gNB log.
        return HOST_LOG_PATH
    return f"{HOST_LOG_PATH}/{gnb.id}-{entry.slug}"


def _image(plan: AddressPlan, gnb: Any, entry: Component) -> dict[str, str]:
    """Image repository + tag for one split function.

    The repository comes from the runner's fixed layout and the tag from this
    function's own OCUDU source revision; the registry is inherited from the
    scenario.  No image reference is written in the config.
    """
    if gnb.ocudu is None:  # pragma: no cover - guarded by config validation
        raise RenderError(
            f"gnbs[{gnb.id}]: a `kind: ocudu` gNB needs an `ocudu` source block"
        )
    testbed = plan.testbed
    return {
        "repository": f"{testbed.cluster.registry}/{OCUDU_COMPONENTS[entry.role].repository}",
        "tag": image_tag_for(gnb.ocudu.sources[entry.role]),
        "pullPolicy": "IfNotPresent",
    }


def _n3_address(pair: PairPlan) -> str:
    if pair.uses_transport_n3:
        return _addr_only(pair.gnb_access_n3_ip)
    return _addr_only(pair.gnb_direct_n3_ip)


def n3_address(pair: PairPlan) -> str:
    """The address the CU-UP advertises as its N3 endpoint (downlink from UPF)."""
    return _n3_address(pair)
