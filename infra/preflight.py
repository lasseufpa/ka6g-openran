"""Read-only checks: is it safe to run this against that cluster?

The important check is the *identity* one.  This installer must never touch the
live testbed, and the way that guarantee is kept is not a comment: every command
runs with ``KUBECONFIG`` pointed at ``infra/generated/<name>/kubeconfig``, and if
that file already exists it must name this cluster, resolve to an address that
belongs to it, and (once the API answers) list exactly the nodes the config
declares.  A kubeconfig that resolves to a different cluster is a hard failure.

Nothing here writes.
"""

from __future__ import annotations

import shutil
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import Infra
from .sh import Runner
from .steps import KUBESPRAY, RICS, Paths

MIN_PYTHON = (3, 11)
REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    fatal: bool = True


@dataclass
class Preflight:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "", *, fatal: bool = True) -> None:
        self.checks.append(Check(name=name, ok=ok, detail=detail, fatal=fatal))

    @property
    def failures(self) -> list[Check]:
        return [check for check in self.checks if not check.ok and check.fatal]

    @property
    def warnings(self) -> list[Check]:
        return [check for check in self.checks if not check.ok and not check.fatal]


def run(infra: Infra, paths: Paths, sh: Runner) -> Preflight:
    preflight = Preflight()

    # -- local tooling ------------------------------------------------------ #
    preflight.add(
        "python",
        sys.version_info >= MIN_PYTHON,
        f"{sys.version_info.major}.{sys.version_info.minor} "
        f"(kubespray's requirements need {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+)",
    )
    for tool in ("git", "helm", "kubectl", "curl"):
        found = shutil.which(tool)
        preflight.add(f"tool/{tool}", found is not None, found or "not on PATH")

    preflight.add(
        "kubespray",
        (KUBESPRAY / "cluster.yml").exists() and (KUBESPRAY / "requirements.txt").exists(),
        f"{KUBESPRAY.relative_to(REPO_ROOT)} (git submodule update --init)",
    )
    if infra.components.near_rt_ric.enabled:
        path = RICS / "near-rt-ric" / "ric-dep" / "bin" / "install"
        preflight.add(
            "submodule/ric-dep",
            path.exists(),
            "rics/near-rt-ric/ric-dep (git submodule update --init)",
        )
    if infra.components.non_rt_ric.enabled:
        preflight.add(
            "submodule/it-dep",
            (RICS / "non-rt-ric" / "it-dep" / "smo-install").exists(),
            "rics/non-rt-ric/it-dep (git submodule update --init)",
        )
    if infra.components.vllm:
        preflight.add(
            "chart/vllm",
            (REPO_ROOT / "vllm-helm-chart" / "Chart.yaml").exists(),
            "vllm-helm-chart/Chart.yaml",
        )

    # -- the scoping that protects the live cluster ------------------------- #
    preflight.add(
        "kubeconfig-scoped",
        sh.base_env.get("KUBECONFIG") == str(paths.kubeconfig),
        f"KUBECONFIG must be {paths.kubeconfig}",
    )
    helm_config = sh.base_env.get("HELM_REPOSITORY_CONFIG", "")
    preflight.add(
        "helm-scoped",
        helm_config.startswith(str(paths.generated)),
        f"HELM_REPOSITORY_CONFIG must live under {paths.generated} "
        "(the operator's ~/.config/helm points `local` at the live ChartMuseum)",
    )
    preflight.add(
        "cluster-protected",
        not infra.cluster.protected,
        f"cluster {infra.cluster.name!r} is protected: apply and destroy refuse it"
        if infra.cluster.protected
        else f"cluster {infra.cluster.name!r} is not protected",
    )

    _check_kubeconfig(infra, paths, preflight)
    _check_nodes_reachable(infra, preflight)
    _check_cluster_identity(infra, sh, preflight)

    for warning in infra.warnings:
        preflight.add(f"config/{warning.split(':')[0]}", False, warning, fatal=False)
    return preflight


def report(preflight: Preflight) -> int:
    """Print the checks.  Returns 0 when nothing fatal failed."""
    for check in preflight.checks:
        state = "ok  " if check.ok else ("FAIL" if check.fatal else "warn")
        print(f"  [{state}] {check.name}: {check.detail}")
    if preflight.failures:
        print(f"\npreflight failed: {len(preflight.failures)} blocker(s)")
        return 1
    print(f"\npreflight passed ({len(preflight.checks)} checks)")
    return 0


# --------------------------------------------------------------------------- #
# Cluster identity
# --------------------------------------------------------------------------- #


def _check_kubeconfig(infra: Infra, paths: Paths, preflight: Preflight) -> None:
    path = paths.kubeconfig
    if not path.exists():
        preflight.add(
            "kubeconfig",
            True,
            "not fetched yet (the `kubeconfig` step creates it)",
            fatal=False,
        )
        return
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        preflight.add("kubeconfig", False, f"{path}: unreadable ({exc})")
        return

    context = str(data.get("current-context") or "")
    clusters = data.get("clusters") or []
    name = clusters[0].get("name") if clusters else None
    server = ((clusters[0] or {}).get("cluster") or {}).get("server") if clusters else None

    preflight.add(
        "kubeconfig/context",
        context == infra.cluster.name and name == infra.cluster.name,
        f"{path}: context {context!r}, cluster {name!r} (expected {infra.cluster.name!r})",
    )

    allowed = {infra.cluster.api_address} | {n.address for n in infra.nodes.values()}
    host = _host_of(str(server or ""))
    preflight.add(
        "kubeconfig/server",
        host in allowed,
        f"{server!r}: host must be cluster.api_address or a declared node "
        f"({', '.join(sorted(allowed))})",
    )


def _check_nodes_reachable(infra: Infra, preflight: Preflight) -> None:
    """TCP-connect to every node's SSH port.

    Cheaper and more decisive than an ansible ping: this is what the `cluster`
    step needs before anything else, and a VM whose sshd is not listening (a
    half-provisioned clone, say) looks perfectly alive to ICMP.
    """
    for node in infra.nodes.values():
        ok, detail = _tcp(node.address, infra.ssh.port)
        preflight.add(f"node/{node.name}", ok, detail)


def _tcp(host: str, port: int, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"{host}:{port} reachable"
    except OSError as exc:
        return False, f"{host}:{port} unreachable ({exc.strerror or exc})"


def _check_cluster_identity(infra: Infra, sh: Runner, preflight: Preflight) -> None:
    if sh.dry_run or not Path(sh.base_env.get("KUBECONFIG", "")).exists():
        return
    out = sh.capture(
        ["kubectl", "get", "nodes", "-o", "jsonpath={.items[*].metadata.name}"], check=False
    )
    if not out:
        preflight.add(
            "cluster/reachable",
            False,
            "the cluster did not answer (not created yet?)",
            fatal=False,
        )
        return
    declared = set(infra.nodes)
    observed = set(out.split())
    preflight.add(
        "cluster/identity",
        observed == declared,
        f"nodes in the cluster: {', '.join(sorted(observed)) or 'none'}; "
        f"declared in the config: {', '.join(sorted(declared))}",
    )


def _host_of(server: str) -> str:
    value = server.split("://", 1)[-1]
    return value.split(":", 1)[0].strip("/")
