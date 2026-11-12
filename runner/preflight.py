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

from .addressing import AddressPlan
from .observability import resolve as resolve_influx
from .sh import Runner

RIC_NAMESPACE = "ricplt"
E2TERM_SERVICE = "service-ricplt-e2term-sctp-alpha"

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

    # -- observability ---------------------------------------------------- //
    try:
        influx = resolve_influx(sh, bucket=plan.testbed.cluster.influx_bucket)
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        result.add("influx", False, str(exc).splitlines()[0])
    else:
        result.add("influx", True, f"{influx.url} ({influx.source})")

    # -- address plan vs the cluster -------------------------------------- //
    _check_duplicate_addresses(plan, sh, result)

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
        planned |= {
            _addr(pair.amf_n2_ip),
            _addr(pair.upf_n3_ip),
            _addr(pair.gnb_direct_n2_ip),
            _addr(pair.gnb_direct_n3_ip),
            _addr(pair.gnb_access_n2_ip),
            _addr(pair.gnb_access_n3_ip),
            _addr(pair.mininet_n2_gw_ip),
            _addr(pair.mininet_n3_gw_ip),
        }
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


def _addr(cidr: str) -> str:
    return cidr.split("/", 1)[0]


def report(preflight: Preflight) -> int:
    for check in preflight.checks:
        state = "ok  " if check.ok else ("FAIL" if check.fatal else "warn")
        print(f"  [{state}] {check.name}: {check.detail}")
    return 0 if not preflight.failures else 1
