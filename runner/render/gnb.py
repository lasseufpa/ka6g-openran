"""OCUDU gNB values + NADs (sparse overrides) for one gNB.

Two things here are not obvious:

* **The NADs are rendered here, not by the chart.**  ``ocudu-nads*.yaml`` are
  static files with the reference deployment's addresses baked in.  The runner
  generates them from the address plan so that switching between ``direct`` and
  ``mininet`` is a consequence of the config, not a manual file swap.

* **The O1 datastore is patched, not duplicated.**  With
  ``o1.enable_ocudu_o1: true`` the chart ignores its ``config:`` block and takes
  the gNB identity from the ``o1Config`` NRM XML.  Rather than copying that
  ~250-line fragment into the runner, we read the chart's own copy and rewrite
  only the identity leaves (PLMN, TAC, gNB id, PCI, AMF address), verifying that
  each substitution actually matched.  A silent non-match would deploy the
  wrong identity, so it is an error.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..addressing import AddressPlan, PairPlan
from ..config import GnbKind
from ..errors import RenderError
from ..ocudu import OCUDU_COMPONENTS, image_tag_for
from ..preflight import E2TERM_PORT
from .cell_overrides import apply_cell_overrides

#: Historical log directory of the reference deployment; later gNBs get a
#: per-instance subdirectory so two gNBs can never share one log file.
HOST_LOG_PATH = "/mnt/debugging-logs"

#: OCUDU's built-in defaults, repeated in the O1 datastore for consistency.
GNB_ID_BIT_LENGTH = 22

NAD_N2 = "ocudu-gnb-n2"
NAD_N3 = "ocudu-gnb-n3"


@dataclass(frozen=True)
class GnbProfile:
    """Everything the rest of the runner needs to know about one implementation.

    Naming a gNB implementation is not a label: the chart to install, the
    release name to uninstall, the Deployment the gates look for and even the
    NAD names differ.  They live here, keyed by :class:`GnbKind`, so adding
    OpenAirInterface or a CU/DU split is a new profile plus a renderer -- the
    steps and the Argo catalog stay untouched because they ask for the profile
    instead of hardcoding "ocudu-gnb".
    """

    #: Helm chart directory under `ran-helm-charts/`.
    chart: str
    #: Helm release name inside the namespace.
    release: str
    #: Deployment name the gates and remediation target.
    deploy: str
    #: NAD names, which are namespace-scoped but still implementation-specific.
    nad_n2: str
    nad_n3: str


PROFILES: dict[GnbKind, GnbProfile] = {
    GnbKind.OCUDU: GnbProfile(
        chart="ocudu-gnb",
        release="ocudu-gnb",
        deploy="ocudu-gnb",
        nad_n2=NAD_N2,
        nad_n3=NAD_N3,
    ),
}


def profile(kind: GnbKind) -> GnbProfile:
    """The naming profile for one implementation.

    Config validation already refuses an unimplemented kind, but this is the
    seam a new one plugs into, so it fails loudly here too rather than rendering
    OCUDU values for something else.
    """
    try:
        return PROFILES[kind]
    except KeyError:  # pragma: no cover - guarded by config validation
        raise RenderError(
            f"no gNB profile for kind {kind.value!r}; implemented: "
            f"{', '.join(sorted(k.value for k in PROFILES))}"
        ) from None

#: Route to the whole 172.21.0.0/16 in mininet mode (the reference NADs do
#: this; the specific /22 blocks are inside it).
WIDE_ROUTE = "172.21.0.0/16"


def chart_values_path() -> Path:
    """``ran-helm-charts/ocudu-gnb/values.yaml`` next to the ``runner`` package."""
    root = Path(__file__).resolve().parents[2]
    return root / "ran-helm-charts" / "ocudu-gnb" / "values.yaml"


def render(
    plan: AddressPlan,
    pair: PairPlan,
    *,
    e2term_addr: str | None = None,
    e2term_port: str = E2TERM_PORT,
) -> dict[str, Any]:
    testbed = plan.testbed
    gnb = pair.pair.gnb
    radio = gnb.radio
    if gnb.ocudu is None:  # pragma: no cover - guarded by config validation
        raise RenderError(
            f"gnbs[{gnb.id}]: a `kind: ocudu` gNB needs an `ocudu` source block"
        )
    sources = gnb.ocudu.sources
    registry = testbed.cluster.registry

    # The fronthaul hardware is the radio's, not the machine's: a node can host
    # several gNBs, each on its own VF.
    if not radio.vf_pci:  # pragma: no cover - guarded by config validation
        raise RenderError(f"gnbs[{gnb.id}].radio.vf_pci is required for gNBs")
    if not radio.sriov_resource:  # pragma: no cover - guarded by config validation
        raise RenderError(
            f"gnbs[{gnb.id}].radio.sriov_resource is required for gNBs"
        )

    log_path = (
        HOST_LOG_PATH if pair.ordinal == 1 else f"{HOST_LOG_PATH}/{gnb.id}"
    )

    values: dict[str, Any] = {
        # The registry and repository layout are inherited from the scenario;
        # the tag is derived from this gNB's OCUDU source revision.
        "image": {
            "repository": f"{registry}/{OCUDU_COMPONENTS['gnb'].repository}",
            "tag": image_tag_for(sources["gnb"]),
            "pullPolicy": "IfNotPresent",
        },
        "nodeSelector": {"kubernetes.io/hostname": gnb.node},
        "persistence": {"hostPath": {"path": log_path}},
        # One interface per plane, always: N2 and N3 each get their own NAD so
        # the transport topology can route them to different switches, and so an
        # outage on one does not have to be an outage on the other.
        "podAnnotations": {
            "k8s.v1.cni.cncf.io/networks": _networks_annotation(gnb.namespace)
        },
        "sriovConfig": {
            "enabled": True,
            "extendedResourceName": radio.sriov_resource,
        },
        "o1": {
            "netconfServer": {
                "service": {"nodePort": pair.netconf_nodeport},
                # The per-release host key + known_hosts Secret the runner also
                # registers with the SMO (runner/o1.py); it keeps the NETCONF
                # identity stable across pod recreations.
                "ssh": {"hostKeySecret": f"{profile(gnb.kind).deploy}-netconf-hostkey"},
                # No StorageClass on the lab clusters: a claim would stay
                # Pending. The host key above is what has to survive, not the
                # running config.
                "persistence": {"enabled": False},
                "image": {
                    "repository": f"{registry}/{OCUDU_COMPONENTS['netconf'].repository}",
                    "tag": image_tag_for(sources["netconf"]),
                    "pullPolicy": "IfNotPresent",
                },
            },
            "o1Adapter": {
                "image": {
                    "repository": f"{registry}/{OCUDU_COMPONENTS['o1_adapter'].repository}",
                    "tag": image_tag_for(sources["o1_adapter"]),
                    "pullPolicy": "IfNotPresent",
                }
            },
        },
        # Same shape as the chart: a mapping of filename -> file contents.  It is
        # ignored while O1 is enabled, but it is what the gNB runs on in the
        # non-O1 path, so it is patched rather than replaced.
        "config": _patched_gnb_config(
            pair,
            e2term_addr=e2term_addr,
            e2term_port=e2term_port,
            dpdk_pci=radio.vf_pci,
        ),
    }

    values["o1Config"] = _patched_o1_config(
        pair, e2term_addr=e2term_addr, e2term_port=e2term_port
    )
    return values


def render_nads(plan: AddressPlan, pair: PairPlan) -> list[dict[str, Any]]:
    """The two N2/N3 NetworkAttachmentDefinitions for this gNB.

    Each plane is rendered independently: one that the config attached to a
    switch gets the emulated-access address and a route through its gateway, one
    that says ``direct`` sits on the core's own subnet with no gateway at all.
    Mixing the two on one gNB is legal -- a control plane can be emulated while
    the user plane is not -- which is why this is not one mode flag.
    """
    testbed = plan.testbed
    gnb = pair.pair.gnb
    master = testbed.cni_iface(gnb.node)
    gnb_profile = profile(gnb.kind)

    if pair.uses_transport_n2:
        n2 = nad(
            name=gnb_profile.nad_n2,
            namespace=gnb.namespace,
            master=master,
            address=pair.gnb_access_n2_ip,
            routes=[
                {"dst": pair.n2_block, "gw": pair.gnb_access_n2_gw},
                {"dst": WIDE_ROUTE, "gw": pair.gnb_access_n2_gw},
            ],
        )
    else:
        # Direct: the gNB sits on the core's own subnet, no gateway.
        n2 = nad(
            name=gnb_profile.nad_n2,
            namespace=gnb.namespace,
            master=master,
            address=pair.gnb_direct_n2_ip,
        )

    if pair.uses_transport_n3:
        n3 = nad(
            name=gnb_profile.nad_n3,
            namespace=gnb.namespace,
            master=master,
            address=pair.gnb_access_n3_ip,
            routes=[{"dst": pair.n3_block, "gw": pair.gnb_access_n3_gw}],
        )
    else:
        n3 = nad(
            name=gnb_profile.nad_n3,
            namespace=gnb.namespace,
            master=master,
            address=pair.gnb_direct_n3_ip,
        )

    return [n2, n3]


# --------------------------------------------------------------------------- //
# helpers
# --------------------------------------------------------------------------- //


def nad(
    *,
    name: str,
    namespace: str,
    master: str,
    address: str,
    routes: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """One static-IP macvlan NetworkAttachmentDefinition.

    Shared with the split renderer: the N2/N3 planes are the same object whether
    one pod attaches both or two pods attach one each -- only ``master`` (the
    CNI interface of the node that will own it) and the addresses differ.
    """
    ipam: dict[str, Any] = {
        "type": "static",
        "addresses": [{"address": address}],
    }
    if routes:
        ipam["routes"] = routes
    config = {
        "cniVersion": "0.3.1",
        "type": "macvlan",
        "master": master,
        "mode": "bridge",
        # PINNED, not random -- see mac_for().
        "mac": mac_for(address),
        "ipam": ipam,
    }
    return {
        "apiVersion": "k8s.cni.cncf.io/v1",
        "kind": "NetworkAttachmentDefinition",
        "metadata": {"name": name, "namespace": namespace},
        # The chart/CNI expects the CNI config as a JSON *string*.
        "spec": {"config": _json_string(config)},
    }


def mac_for(address: str) -> str:
    """A deterministic, locally-administered MAC for one static NAD address.

    WHY (2026-12-07): macvlan invents a random MAC per pod SANDBOX while the
    address is static, so every pod recreation invalidates every peer's ARP
    entry for that address -- the entries are keyed by IP and keep pointing at
    the previous pod's MAC. Observed on the live testbed: after the AMF was
    recreated, the gNB's neighbour entry for 172.21.6.94 was a dead MAC, its N2
    connect timed out, and the gNB re-opened NGAP associations until Open5GS
    dropped the duplicate. Deriving the MAC from the address makes the
    IP<->MAC pair stable for the lifetime of the address, so a cached entry
    stays VALID across restarts of either side.

    The 02 prefix sets the locally-administered and unicast bits; the last three
    octets come from the address, which the addressing plan keeps unique. A
    ``/prefix`` suffix (the NAD stores "addr/len") is ignored.
    """
    parts = address.split("/", 1)[0].split(".")
    if len(parts) != 4 or any(not p.isdigit() for p in parts):
        raise RenderError(f"cannot derive a MAC address from {address!r}")
    o2, o3, o4 = (int(p) for p in parts[1:])
    return f"02:aa:00:{o2:02x}:{o3:02x}:{o4:02x}"



def _json_string(value: Any) -> str:
    import json

    return json.dumps(value, indent=2)


def _networks_annotation(namespace: str) -> str:
    """Multus pod annotation.

    Kept byte-identical to the reference ``values.yaml`` (two-space indent) so
    that rendering the reference config produces a manifest that diffs clean
    against the hand-maintained one -- an empty diff is the cheapest possible
    regression check.
    """
    return networks_annotation(namespace)


def networks_annotation(
    namespace: str, planes: tuple[str, ...] = ("n2", "n3")
) -> str:
    """Multus annotation for the subset of planes one pod attaches.

    A split gNB terminates N2 on the CU-CP and N3 on the CU-UP, so each of those
    pods attaches exactly one NAD; the DU attaches neither.  Building the
    annotation from a list keeps that a parameter instead of three copies of the
    same JSON with different lines removed.
    """
    gnb_profile = PROFILES[GnbKind.OCUDU]
    entries = [
        f'  {{"name": "'
        f'{gnb_profile.nad_n2 if plane == "n2" else gnb_profile.nad_n3}", '
        f'"namespace": "{namespace}", "interface": "{plane}"}}'
        for plane in planes
    ]
    return "[\n" + ",\n".join(entries) + "\n]"


def _eal_args(pci: str) -> str:
    """DPDK EAL arguments with the node's VF.

    The lcore map is a physical-CPU mask and must satisfy two constraints:
    it has to cover every CPU the app pins threads to (``expert_execution.
    affinities``: main_pool 6-21, OFH timing 19-20, txrx 21 in the non-O1 config
    path, and the equivalent app defaults in O1 mode), and it has to stay
    inside the container's cpuset (6-31 on the RAN node).  A mask narrower than
    the affinities makes sched_setaffinity fail and the DU aborts at startup;
    keep it equal to <eal_args> in the chart's O1 template.
    """
    return f"--lcores (0-15)@(6-21) --socket-mem=2048 -a {pci}"


def _addr_only(cidr: str) -> str:
    return cidr.split("/", 1)[0]


def _chart_values() -> dict[str, Any]:
    path = chart_values_path()
    if not path.exists():  # pragma: no cover - repo layout guard
        raise RenderError(f"{path}: OCUDU chart values not found")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _patched_gnb_config(
    pair: PairPlan, *, e2term_addr: str | None, e2term_port: str, dpdk_pci: str
) -> dict[str, str]:
    """Patch the non-O1 ``config`` block (``{filename: contents}``).

    Only used when ``o1.enable_ocudu_o1`` is false, but it must still be right:
    the chart renders one ConfigMap per entry of this map, so emitting a
    differently shaped override (e.g. ``gnb_id`` as a direct key) would produce
    a config file the gNB cannot parse.

    Patches are applied as literal replacements of the value read from the
    chart's own copy, which keeps every comment and the file's formatting while
    still failing loudly if the layout changes.
    """
    path = chart_values_path()
    template = _chart_values().get("config")
    if not isinstance(template, dict) or not template:
        raise RenderError(
            f"{path}: `config` is missing or is not a mapping of filename -> content"
        )

    out: dict[str, str] = {}
    for filename, content in template.items():
        if not isinstance(content, str):
            raise RenderError(f"{path}: config[{filename!r}] is not text")
        out[filename] = _patch_gnb_text(
            content,
            pair,
            e2term_addr=e2term_addr,
            e2term_port=e2term_port,
            dpdk_pci=dpdk_pci,
            where=f"{path}: config[{filename!r}]",
        )
    return out


def _patch_gnb_text(
    content: str,
    pair: PairPlan,
    *,
    e2term_addr: str | None,
    e2term_port: str,
    dpdk_pci: str,
    where: str,
) -> str:
    """Replace identity/AMF/E2/EAL leaves inside the rendered gNB config."""
    radio = pair.pair.gnb.radio
    parsed = yaml.safe_load(content)
    if not isinstance(parsed, dict):  # pragma: no cover - defensive
        return content

    replacements: list[tuple[str, str, str]] = []

    old_gnb_id = parsed.get("gnb_id")
    if old_gnb_id is not None:
        replacements.append(
            (f"gnb_id: {old_gnb_id}", f"gnb_id: {radio.gnb_id}", "gnb_id")
        )

    amf = ((parsed.get("cu_cp") or {}).get("amf") or {})
    old_amf = amf.get("addr")
    # `amf_target` rather than `amf_n2_ip`: the target is the bare address the
    # socket dials, while the NAD address carries its prefix length.
    new_amf = pair.amf_target
    if old_amf and old_amf != new_amf:
        replacements.append((f"addr: {old_amf}", f"addr: {new_amf}", "AMF address"))

    # 26.10 takes `e2.addrs`/`e2.bind_addrs` lists (SCTP multi-homing); the old
    # scalar `addr` survives only as a deprecated alias, so both are handled.
    e2 = ((parsed.get("e2") or {}))
    old_e2 = e2.get("addr")
    if e2term_addr and old_e2 and old_e2 != e2term_addr:
        replacements.append(
            (f"addr: {old_e2}", f"addr: {e2term_addr}", "E2 address")
        )

    # The port moves when the RIC is reinstalled from a different ric-dep
    # release (36421 -> 36422); a stale one leaves the gNB with an E2 agent that
    # never connects and logs nothing an operator would search for.
    old_e2_port = (parsed.get("e2") or {}).get("port")
    if old_e2_port is not None and str(old_e2_port) != str(e2term_port):
        replacements.append(
            (f"port: {old_e2_port}", f"port: {e2term_port}", "E2 port")
        )

    eal = (parsed.get("hal") or {}).get("eal_args")
    if eal:
        replacements.append((str(eal), _eal_args(dpdk_pci), "EAL args"))

    # The cell centre is a property of the RADIO: the chart ships one ARFCN and
    # one band, and a site that tunes elsewhere must not deploy the reference
    # frequency.  Both leaves live under `cell_cfg`; a layout change is an
    # error, never a silent fallback to the chart's value.
    cell = parsed.get("cell_cfg") or {}
    if radio.dl_arfcn is not None:
        old_arfcn = cell.get("dl_arfcn")
        if old_arfcn is None:
            raise RenderError(
                f"{where}: could not patch the non-O1 config (dl_arfcn): no "
                f"cell_cfg.dl_arfcn leaf found. The chart's layout changed - "
                f"update runner/render/gnb.py rather than deploying a wrong "
                f"frequency."
            )
        if int(old_arfcn) != radio.dl_arfcn:
            replacements.append(
                (
                    f"dl_arfcn: {old_arfcn}",
                    f"dl_arfcn: {radio.dl_arfcn}",
                    "downlink ARFCN",
                )
            )
    if radio.band is not None:
        old_band = cell.get("band")
        if old_band is None:
            raise RenderError(
                f"{where}: could not patch the non-O1 config (band): no "
                f"cell_cfg.band leaf found. The chart's layout changed - "
                f"update runner/render/gnb.py rather than deploying a wrong band."
            )
        if int(old_band) != radio.band:
            replacements.append(
                (f"band: {old_band}", f"band: {radio.band}", "band")
            )

    patched = content
    for old, new, label in replacements:
        if old not in patched:
            raise RenderError(
                f"{where}: could not patch the non-O1 config ({label}): "
                f"{old!r} not found. The chart's layout changed - update "
                f"runner/render/gnb.py rather than deploying a wrong config."
            )
        patched = patched.replace(old, new, 1)

    # E2 addresses are a YAML flow list, so they are rewritten by shape rather
    # than by the literal read back from the file (which would be a Python list).
    if e2term_addr and e2.get("addrs"):
        patched, count = re.subn(
            r"(?m)^(\s*addrs:\s*)\[[^\]]*\]",
            lambda match: f"{match.group(1)}[{e2term_addr}]",
            patched,
            count=1,
        )
        if not count:  # pragma: no cover - guarded by the e2.get above
            raise RenderError(
                f"{where}: could not patch the non-O1 config (E2 address): "
                f"no 'addrs: [...]' leaf found."
            )

    # Which VF the DU binds and which MAC the O-RU answers on are properties of
    # the RADIO, not of the chart.  The chart ships placeholders, so without
    # this the gNB binds a VF that does not exist on the host and addresses a
    # MAC nobody owns: it comes up and carries nothing.
    patched = _patch_ofh_hardware(patched, dpdk_pci, radio.ru_mac, where)
    return patched


def _patch_ofh_hardware(
    text: str, vf_pci: str, ru_mac: str | None, where: str
) -> str:
    """Point the OFH leaves at this radio's VF and O-RU MAC."""
    iface = re.search(r"network_interface:\s*(\S+)", text)
    if iface is None:
        raise RenderError(
            f"{where}: could not patch the non-O1 config (network_interface): "
            f"no leaf found. The chart's layout changed - update "
            f"runner/render/gnb.py rather than deploying a wrong config."
        )
    if iface.group(1) != vf_pci:
        text = text[: iface.start(1)] + vf_pci + text[iface.end(1) :]

    if ru_mac:
        mac = re.search(r'ru_mac_addr:\s*"?([0-9A-Fa-f:]{17})"?', text)
        if mac is None:
            raise RenderError(
                f"{where}: could not patch the non-O1 config (ru_mac_addr): "
                f"no leaf found. The chart's layout changed - update "
                f"runner/render/gnb.py rather than deploying a wrong config."
            )
        if mac.group(1).lower() != ru_mac.lower():
            # Always re-quote: a bare MAC is a sexagesimal int in YAML 1.1.
            text = text[: mac.start()] + f'ru_mac_addr: "{ru_mac}"' + text[mac.end() :]
    return text


def _patched_o1_config(
    pair: PairPlan, *, e2term_addr: str | None = None, e2term_port: int = E2TERM_PORT
) -> dict[str, str]:
    """Rewrite the identity leaves of the chart's O1 datastore.
    values are patched.  Every substitution is counted and a zero count is an
    error: deploying a gNB with the reference identity because a regex stopped
    matching is exactly the failure mode this indirection must not have.
    """
    path = chart_values_path()
    if not path.exists():  # pragma: no cover - repo layout guard
        raise RenderError(f"{path}: OCUDU chart values not found")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    template = raw.get("o1Config")
    if not isinstance(template, dict) or not template:
        raise RenderError(
            f"{path}: `o1Config` is missing or is not a mapping of "
            f"filename -> content"
        )

    radio = pair.pair.gnb.radio
    gnb = pair.pair.gnb
    # (pattern, replacement, human description)
    substitutions: list[tuple[str, str, str]] = [
        (r"<gNBId>\d+</gNBId>", f"<gNBId>{radio.gnb_id}</gNBId>", "gNBId"),
        (r"<mcc>\d{3}</mcc>", f"<mcc>{radio.plmn.mcc}</mcc>", "MCC"),
        (r"<mnc>\d{2,3}</mnc>", f"<mnc>{radio.plmn.mnc}</mnc>", "MNC"),
        (r"<nRPCI>\d+</nRPCI>", f"<nRPCI>{radio.pci}</nRPCI>", "NR PCI"),
        (r"<nRTAC>\d+</nRTAC>", f"<nRTAC>{radio.tac}</nRTAC>", "NR TAC"),
        (
            r"<nTNTAClist>\d+</nTNTAClist>",
            f"<nTNTAClist>{radio.tac}</nTNTAClist>",
            "TAC list",
        ),
        (r"<tac>\d{4}</tac>", f"<tac>{radio.tac:04x}</tac>", "TAI TAC"),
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
            r"\g<1>" + radio.vf_pci,
            "OFH EAL args",
        ),
    ]

    # E2 lives in the datastore (ocudu_e2_extensions) since 26.10, so the RIC
    # endpoint is patched here like the AMF one. Only the CU-CP carries the
    # connection leaves, which is why there is exactly one <addrs>. The port is
    # anchored on <addrs>: `remote_control` has a <port> of its own.
    if e2term_addr:
        substitutions.append(
            (r"<addrs>[^<]*</addrs>", f"<addrs>{e2term_addr}</addrs>", "E2 RIC address")
        )
    substitutions.append(
        (
            r"(<addrs>[^<]*</addrs>\s*<port>)\d+(</port>)",
            rf"\g<1>{e2term_port}\g<2>",
            "E2 RIC port",
        )
    )

    # Same reason as the non-O1 patch: the O-RU MAC is the radio's, and the
    # chart only carries a placeholder.  Optional, so it is added only when the
    # config states one.
    if radio.ru_mac:
        substitutions.append(
            (
                r"<ru_mac_addr>[^<]*</ru_mac_addr>",
                f"<ru_mac_addr>{radio.ru_mac}</ru_mac_addr>",
                "OFH RU MAC",
            )
        )

    # The cell centre: TDD (n78) uses one ARFCN for both directions, exactly as
    # the chart's datastore does, so both leaves move together.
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

    counts = {label: 0 for _, _, label in substitutions}
    patched_files: dict[str, str] = {}
    for filename, content in template.items():
        if not isinstance(content, str):
            raise RenderError(f"{path}: o1Config[{filename!r}] is not text")
        original = content
        for pattern, replacement, label in substitutions:
            content, count = re.subn(pattern, replacement, content)
            counts[label] += count
        if content.count("<") != original.count("<"):
            raise RenderError(
                f"{path}: patching o1Config[{filename!r}] changed the XML "
                f"structure; refusing to deploy a malformed datastore"
            )
        # The scenario's own OCUDU parameters last: they are explicit, and the
        # datastore is the config the gNB actually runs on.
        patched_files[filename] = apply_cell_overrides(
            content,
            gnb.ocudu.config if gnb.ocudu else None,
            where=f"{path}: o1Config[{filename!r}]",
        )

    missing = [label for label, count in counts.items() if count == 0]
    if missing:
        raise RenderError(
            f"{path}: could not patch the O1 datastore ({', '.join(missing)}): no "
            f"match in any o1Config file. The chart's NRM layout changed - update "
            f"runner/render/gnb.py so the gNB is not deployed with the wrong identity."
        )
    return patched_files
