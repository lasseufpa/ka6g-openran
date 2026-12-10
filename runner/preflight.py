"""Read-only checks: is this config valid *for this cluster*?

Scope discipline: the runner only checks what the Argo gates cannot see.

* Argo runs **inside** the cluster: it verifies the health of a deployment that
  already exists.  It cannot tell you that a node has no SR-IOV resource, that
  the registry is unreachable, or that two pairs were allocated the same
  address -- those are properties of the *config* and of the *hardware*.
* Nothing here writes.  ``apply`` is the only command that mutates.

The duplicate-address scan exists because one namespace per instance means NAD
*names* repeat across namespaces; copying a whole namespace is therefore the
easiest way to end up with two macvlans holding the same IP on one NIC, which
presents as random packet loss rather than an error.
"""

from __future__ import annotations

import json
import re
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import o1 as o1_mod
from .addressing import AddressPlan
from .observability import resolve as resolve_influx
from .sh import Runner

RIC_NAMESPACE = "ricplt"
E2TERM_SERVICE = "service-ricplt-e2term-sctp-alpha"

#: The port the rAppManager API listens on inside its pod.  The Service in front
#: of it is a NodePort, and its NAME differs between installs (`rappmanager` on
#: the live cluster, `rappmanager-exposed` in the upstream examples), so it is
#: found by the port it exposes rather than by name.
RAPP_MANAGER_PORT = 8080

#: The SCTP service port used when the Service cannot be read.  It is a
#: FALLBACK, not the truth: a RIC reinstall can move this port (36421 -> 36422
#: between ric-dep releases) and a gNB dialling the old one comes up with an E2
#: agent that silently never connects.  :func:`resolve_e2term` reads the real
#: value from the Service.
E2TERM_PORT = "36421"

IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def resolve_e2term(sh: Runner) -> tuple[str | None, str]:
    """The E2 terminator as the gNB must dial it: ClusterIP and Service port.

    Both come from the Service object, for the same reason every other address
    in this runner is derived instead of typed: the RIC is redeployed from a
    different chart than the one this scenario was written against, and the
    failure mode of a stale port is a gNB that starts, logs nothing useful and
    never sends E2.
    """

    def _field(jsonpath: str) -> str | None:
        out = sh.capture(
            [
                "kubectl",
                "-n",
                RIC_NAMESPACE,
                "get",
                "service",
                E2TERM_SERVICE,
                "-o",
                f"jsonpath={jsonpath}",
            ],
            check=False,
        )
        out = (out or "").strip()
        return out or None

    addr = _field("{.spec.clusterIP}")
    port = _field("{.spec.ports[0].port}") or E2TERM_PORT
    return addr, port


def resolve_rappmanager(sh: Runner) -> tuple[str | None, str]:
    """The rAppManager's NodePort, or why it could not be found.

    ``rappctl`` would look for a Service literally called ``rappmanager-exposed``
    and silently fall back to ``http://<host>:8080`` when it is named otherwise --
    which is exactly what happens on this cluster (``nonrtric/rappmanager``,
    NodePort 31292).  A fallback that dials the wrong port fails with a bare
    connection error minutes later, so the port is derived here and passed to the
    tool explicitly.
    """
    # Imported here, not at module level: `runner.render` imports this module
    # for E2TERM_PORT, so a top-level import would be a cycle.
    from .render import rapps as rapps_render

    raw = sh.capture(
        ["kubectl", "-n", rapps_render.RAPP_NAMESPACE, "get", "service", "-o", "json"],
        check=False,
    )
    if not raw:
        return None, f"could not list Services in {rapps_render.RAPP_NAMESPACE}"
    try:
        items = json.loads(raw).get("items", [])
    except json.JSONDecodeError:
        return None, f"unparsable Service list in {rapps_render.RAPP_NAMESPACE}"

    # Several Services in `nonrtric` expose port 8080 (`dmeparticipant` does
    # too), so the name decides first and the NodePort only breaks ties within a
    # name family: a ClusterIP `dmeparticipant` must never win over the
    # rAppManager's NodePort.
    candidates: list[tuple[tuple[int, int, str], str, str]] = []
    for item in items:
        name = str(item.get("metadata", {}).get("name", ""))
        for port in (item.get("spec") or {}).get("ports") or []:
            if port.get("port") != RAPP_MANAGER_PORT:
                continue
            node_port = str(port.get("nodePort") or "")
            lowered = name.lower()
            if lowered == "rappmanager-exposed":
                family = 0
            elif "rappmanager" in lowered:
                family = 1
            else:
                family = 2
            candidates.append(((family, 0 if node_port else 1, name), name, node_port))
    if not candidates:
        return None, (
            f"no Service in {rapps_render.RAPP_NAMESPACE} exposes port "
            f"{RAPP_MANAGER_PORT} (is the Non-Rt RIC rAppManager installed?)"
        )
    _, name, node_port = sorted(candidates)[0]
    if not node_port:
        return None, (
            f"{rapps_render.RAPP_NAMESPACE}/{name} is a ClusterIP Service; the "
            f"runner reaches the rAppManager from the host, so it needs a "
            f"NodePort"
        )
    return node_port, f"{rapps_render.RAPP_NAMESPACE}/{name} -> nodePort {node_port}"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    fatal: bool = True


@dataclass
class Preflight:
    checks: list[Check] = field(default_factory=list)
    e2term_addr: str | None = None
    #: The SCTP Service port the gNB and NORI must dial (derived, not typed).
    e2term_port: str = E2TERM_PORT

    def add(self, name: str, ok: bool, detail: str = "", *, fatal: bool = True) -> None:
        self.checks.append(Check(name=name, ok=ok, detail=detail, fatal=fatal))

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.fatal]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and not c.fatal]


def run(plan: AddressPlan, sh: Runner) -> Preflight:
    result = Preflight()
    testbed = plan.testbed

    # -- tooling ---------------------------------------------------------- //
    for tool in ("kubectl", "helm"):
        result.add(f"tool:{tool}", shutil.which(tool) is not None, tool)
    if testbed.xapps:
        # dms_cli is a host tool from ric-dep; only needed when xApps are enabled.
        result.add(
            f"tool:dms_cli",
            shutil.which("dms_cli") is not None,
            "needed to onboard/install the xApps",
        )
    if testbed.rapps:
        # `rappctl` is a bash script, but it shells out to these: zip and helm to
        # build the CSAR, curl to drive the rAppManager API, jq to read the
        # instance id back out of the create-instance response.
        for tool, why in (
            ("zip", "generate.sh packs the CSAR"),
            ("curl", "rappctl calls the rAppManager API"),
            ("jq", "rappctl reads rappInstanceId from the response"),
        ):
            result.add(f"tool:{tool}", shutil.which(tool) is not None, why)

    # -- nodes ------------------------------------------------------------ //
    for name in sorted({*_referenced_nodes(plan)}):
        exists = sh.ok(["kubectl", "get", "node", name])
        result.add(f"node:{name}", exists, "kubectl get node")
        if not exists:
            continue
        allocatable = sh.capture(
            ["kubectl", "get", "node", name, "-o", "jsonpath={.status.allocatable}"],
            check=False,
        )
        # One node can host several radios, each on its own VF and therefore its
        # own extended resource; check what each gNB actually asks for.
        radios = [
            g for g in testbed.gnbs if g.node == name and g.radio.sriov_resource
        ]
        if radios:
            try:
                alloc = json.loads(allocatable or "{}")
            except json.JSONDecodeError:
                alloc = {}
            for gnb in radios:
                resource = str(gnb.radio.sriov_resource)
                present = resource in alloc
                result.add(
                    f"sriov:{name}:{resource}",
                    present,
                    f"{resource} in node allocatable (gNB {gnb.id})"
                    + (
                        ""
                        if present
                        else " (is the SR-IOV operator configured for this node?)"
                    ),
                )

    # -- registry --------------------------------------------------------- //
    registry = testbed.cluster.registry
    reachable, detail = _registry_reachable(registry)
    result.add(f"registry:{registry}", reachable, detail)

    # -- RIC (prerequisite, never installed by this runner) --------------- //
    for deployment in ("deployment-ricplt-e2mgr", "deployment-ricplt-e2term-alpha"):
        result.add(
            f"ric:{deployment}",
            sh.ok(["kubectl", "-n", RIC_NAMESPACE, "get", "deployment", deployment]),
            f"the near-RT RIC is a prerequisite, not deployed by this runner",
        )

    result.e2term_addr, result.e2term_port = resolve_e2term(sh)
    result.add(
        "ric:e2term-address",
        result.e2term_addr is not None,
        f"{RIC_NAMESPACE}/{E2TERM_SERVICE} -> "
        f"{result.e2term_addr or 'not found'}:{result.e2term_port}",
    )

    # -- O1 (the SMO `infra` installs; reported, never fatal) -------------- //
    # Every OCUDU function is an O1 managed element, so the registration step
    # is always in the plan -- but a cluster without the SMO is a valid
    # deployment, and the step skips itself there.  A warning row keeps "not
    # registered" distinguishable from "never asked" without blocking an apply
    # that has nothing to do with O1.
    sdnc = o1_mod.target(sh)
    result.add(
        "o1:sdnc",
        sdnc is not None,
        (
            f"{o1_mod.SMO_NAMESPACE}/{o1_mod.SDNC_SERVICE} -> port {sdnc.port}"
            if sdnc is not None
            else f"{o1_mod.SMO_NAMESPACE}/{o1_mod.SDNC_SERVICE} not found: "
            "O1 registration will be skipped"
        ),
        fatal=False,
    )

    # -- rApp prerequisites (Non-Rt RIC + ChartMuseum, neither ours) -------- //
    if testbed.rapps:
        node_port, detail = resolve_rappmanager(sh)
        result.add("rapp:rappmanager", node_port is not None, detail)
        # The rAppManager publishes the rApp chart to ChartMuseum and the ACM
        # deploys from that same URL, so an unreachable ChartMuseum fails the
        # deploy later with an opaque ACM error. Check the rendered address.
        portal = (
            f"http://{testbed.cluster.access_ip}:"
            f"{testbed.cluster.chartmuseum_port}/api/charts"
        )
        reachable, detail = _http_answers(portal)
        result.add("rapp:chartmuseum", reachable, detail)

    # -- observability ---------------------------------------------------- //
    try:
        influx = resolve_influx(sh, bucket=plan.testbed.cluster.influx_bucket)
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        result.add("influx", False, str(exc).splitlines()[0])
    else:
        result.add("influx", True, f"{influx.url} ({influx.source})")

    # -- address plan vs the cluster -------------------------------------- //
    _check_duplicate_addresses(plan, sh, result)
    _check_l2_collisions(plan, sh, result)

    for warning in testbed.warnings:
        result.add("config-warning", False, warning, fatal=False)
    return result


def _referenced_nodes(plan: AddressPlan) -> set[str]:
    testbed = plan.testbed
    names = {gnb.node for gnb in testbed.gnbs}
    names |= {core.control_node for core in testbed.cores if core.control_node}
    names |= {core.upf_node for core in testbed.cores if core.upf_node}
    if testbed.transport.node:
        names.add(testbed.transport.node)
    return names


def _registry_reachable(registry: str) -> tuple[bool, str]:
    url = f"http://{registry}/v2/_catalog"
    try:
        with urllib.request.urlopen(url, timeout=4) as response:  # noqa: S310
            payload = response.read(200).decode("utf-8", "replace")
        return True, f"{url} -> {response.status} {payload.strip()[:80]}"
    except urllib.error.HTTPError as exc:
        # A 401 still proves the registry answers.
        return True, f"{url} -> HTTP {exc.code} (registry answering)"
    except Exception as exc:  # noqa: BLE001 - any network error is a failure
        return False, f"{url} -> {exc}"


def _http_answers(url: str) -> tuple[bool, str]:
    """Does *something* answer at this URL?  An error status still counts."""
    try:
        with urllib.request.urlopen(url, timeout=4) as response:  # noqa: S310
            return True, f"{url} -> {response.status}"
    except urllib.error.HTTPError as exc:
        return True, f"{url} -> HTTP {exc.code} (answering)"
    except Exception as exc:  # noqa: BLE001 - any network error is a failure
        return False, f"{url} -> {exc}"


def _check_duplicate_addresses(plan: AddressPlan, sh: Runner, result: Preflight) -> None:
    raw = sh.capture(
        ["kubectl", "get", "network-attachment-definitions", "-A", "-o", "json"],
        check=False,
    )
    if not raw:
        result.add(
            "addresses:unique",
            False,
            "could not list NetworkAttachmentDefinitions",
            fatal=False,
        )
        return
    try:
        items = json.loads(raw).get("items", [])
    except json.JSONDecodeError:
        result.add("addresses:unique", False, "unparsable NAD list", fatal=False)
        return

    existing: dict[str, str] = {}
    for item in items:
        meta = item.get("metadata", {})
        where = f"{meta.get('namespace')}/{meta.get('name')}"
        config = (item.get("spec") or {}).get("config") or ""
        for address in IPV4.findall(config):
            existing.setdefault(address, where)

    clashes: list[str] = []
    planned: set[str] = set()
    for pair in plan.pairs:
        own = [
            pair.amf_n2_ip,
            pair.upf_n3_ip,
            pair.gnb_direct_n2_ip,
            pair.gnb_direct_n3_ip,
            pair.gnb_access_n2_ip,
            pair.gnb_access_n3_ip,
            pair.mininet_n2_gw_ip,
            pair.mininet_n3_gw_ip,
        ]
        planned |= {_addr(one) for one in own if one}
    # Planned addresses that already exist are fine if they belong to this
    # deployment (idempotent re-apply); a clash between two *planned* addresses
    # is caught earlier by addressing._assert_consistent.  What matters here is
    # one address appearing in two different namespaces.
    by_address: dict[str, set[str]] = {}
    for address, where in existing.items():
        if address in planned:
            by_address.setdefault(address, set()).add(where)
    for address, places in by_address.items():
        if len(places) > 1:
            clashes.append(f"{address}: {', '.join(sorted(places))}")

    result.add(
        "addresses:unique",
        not clashes,
        "; ".join(clashes) if clashes else f"{len(existing)} NAD addresses scanned",
    )


# The AMF carries a macvlan interface on the radios' own L2, which makes its pod
# the one vantage inside the cluster from which a candidate address can be
# probed. The name is the chart's release-derived deployment name, the same one
# ops/scripts/lib.sh uses.
_AMF_DEPLOY = "open5gs-amf"


def _check_l2_collisions(plan: AddressPlan, sh: Runner, result: Preflight) -> None:
    """Refuse an address that the shared L2 already answers for.

    The site's L2 is shared with equipment the cluster cannot see, so nothing the
    API server knows can say whether a planned address is free. On 2026-12-07 two
    foreign radios held two addresses this runner was about to hand to a gNB, and
    the failure that followed (NG Setup refused, gNB crash loop) looked like a
    cluster fault from every angle available in-cluster.

    Two things make the answer trustworthy:

    * the expected MAC is the one the NAD pins for the address
      (``render.gnb.mac_for``), so a reply carrying OUR mac is an ordinary
      re-apply of a working deployment -- without that distinction every
      re-apply would report a collision;
    * "no reply because there is no route" is NOT evidence of a free address. A
      host without a route into the plane's subnet answers nothing at all, which
      is exactly how the red herring started in the first place.
    """
    from runner.render.gnb import mac_for  # render/__init__ imports preflight

    candidates: list[tuple[str, str]] = []  # (address, mac this NAD pins)
    for pair in plan.pairs:
        # Only a plane that sits on the core's own L2 is probeable here: a plane
        # the transport carries lives in an address space this runner generates,
        # and the core reaches it through the Mininet gateway rather than by ARP,
        # so there would be no MAC evidence either way.
        planned_pairs = []
        if not pair.uses_transport_n2:
            planned_pairs.append(pair.gnb_direct_n2_ip)
        if not pair.uses_transport_n3:
            planned_pairs.append(pair.gnb_direct_n3_ip)
        for cidr in planned_pairs:
            address = _addr(cidr)
            candidates.append((address, mac_for(address).lower()))
    if not candidates:
        return

    core = plan.cores[0].core
    # `$3 == "0x2"` is ATF_COM: only a COMPLETE entry carries a real MAC. An
    # unresolved entry prints 00:00:00:00:00:00, which is the signature of a
    # probe nobody answered -- reading that as an occupant blocked a free address
    # the first time this ran against the live L2.
    script = (
        "for a in " + " ".join(address for address, _ in candidates) + "; do "
        'out=$(ping -c1 -W1 "$a" 2>&1); '
        "m=$(awk -v ip=\"$a\" '$1==ip && $3==\"0x2\" {print $4}' /proc/net/arp); "
        'case "$out" in '
        '*"Network is unreachable"*) echo "$a unreachable ${m:-none}";; '
        '*) echo "$a probed ${m:-none}";; '
        "esac; done"
    )
    out = sh.capture(
        ["kubectl", "-n", core.namespace, "exec", f"deploy/{_AMF_DEPLOY}",
         "--", "sh", "-c", script],
        check=False,
    )
    if not out:
        result.add(
            "addresses:l2-free",
            False,
            f"could not probe the L2 (no {core.namespace}/{_AMF_DEPLOY} to probe "
            "from): the radio addresses below will be used UNVERIFIED",
            fatal=False,
        )
        return

    expected = dict(candidates)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        address, how, mac = parts
        name = f"addresses:l2-free:{address}"
        if how == "unreachable":
            result.add(
                name,
                False,
                f"{address}: the probe has no route here, so the L2 was NOT "
                "checked",
                fatal=False,
            )
        elif mac == "none":
            result.add(name, True, f"{address}: nothing answers on the L2")
        elif mac.lower() == expected.get(address):
            result.add(
                name,
                True,
                f"{address}: held by this deployment's own MAC {mac} (re-apply)",
            )
        else:
            result.add(
                name,
                False,
                f"{address}: answers from {mac}, which is not this deployment — "
                f"another device holds it; move the radio (cores[].direct_host_start)",
            )


def _addr(cidr: str) -> str:
    return cidr.split("/", 1)[0]


def report(preflight: Preflight) -> int:
    for check in preflight.checks:
        state = "ok  " if check.ok else ("FAIL" if check.fatal else "warn")
        print(f"  [{state}] {check.name}: {check.detail}")
    return 0 if not preflight.failures else 1
