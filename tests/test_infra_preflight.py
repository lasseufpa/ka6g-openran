"""`infra/preflight.py`: the two checks that decide whether apply is safe.

Everything else in preflight is a tool or submodule check; these two are about
identity and reachability, and both are things that failed silently in practice:

* a VM whose sshd is not listening answers ping and looks fine (found while
  testing against three freshly cloned VMs -- two of them had no sshd);
* a kubeconfig that resolves elsewhere must be refused, not trusted.
"""

from __future__ import annotations

import socket

from infra import preflight


def test_tcp_reports_a_listening_port() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        ok, detail = preflight._tcp("127.0.0.1", port, timeout=1)
    finally:
        server.close()
    assert ok is True
    assert "reachable" in detail


def test_tcp_reports_a_closed_port() -> None:
    # Port 1 on loopback: nothing listens there, and connecting is immediate.
    ok, detail = preflight._tcp("127.0.0.1", 1, timeout=1)
    assert ok is False
    assert "unreachable" in detail


def test_host_of_strips_scheme_and_port() -> None:
    assert preflight._host_of("https://10.0.0.10:6443") == "10.0.0.10"
    assert preflight._host_of("https://api.example:6443/path") == "api.example"


def test_unreachable_node_is_a_blocker(tmp_path, capsys) -> None:
    """A node that cannot be reached must fail preflight, not warn."""
    import yaml

    from infra import cli

    root = tmp_path
    doc = {
        "cluster": {
            "name": "t",
            "kube_version": "1.35.1",
            "api_address": "127.0.0.1",
            "inventory_dir": str(root / "inv"),
        },
        "ssh": {"user": "u", "password": "p", "port": 1},  # port 1: nothing listens
        "nodes": {"n1": {"address": "127.0.0.1", "roles": ["control_plane", "etcd", "worker"]}},
        "components": {},
    }
    path = root / "cluster.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    assert cli.main(["preflight", "-c", str(path), "--out", str(root / "gen")]) == 3
    out = capsys.readouterr().out
    assert "node/n1" in out and "unreachable" in out


# --------------------------------------------------------------------------- #
# Self-hosted control node
# --------------------------------------------------------------------------- #
#
# kubespray installs kubectl and helm on the control-plane nodes during
# `cluster.yml`.  When the installer runs on one of those nodes they are not
# prerequisites; on a separate control machine (or a worker node) they are.


def _sample_infra():
    from infra import config

    return config.parse(
        {
            "cluster": {
                "name": "t",
                "kube_version": "1.35.1",
                "api_address": "10.0.0.1",
            },
            "ssh": {"user": "u", "password": "p"},
            "nodes": {
                "cp1": {
                    "address": "10.0.0.1",
                    "roles": ["control_plane", "etcd", "worker"],
                },
                "wk1": {"address": "10.0.0.2", "roles": ["worker"]},
            },
            "components": {},
        }
    )


def _tooling(local_node):
    result = preflight.Preflight()
    preflight._check_tooling(local_node, result)
    return result


def test_local_node_detected_by_address(monkeypatch) -> None:
    infra = _sample_infra()
    monkeypatch.setattr(preflight, "_local_addresses", lambda: {"10.0.0.2"})
    node = preflight._local_node(infra)
    assert node is not None and node.name == "wk1"


def test_local_node_detected_by_hostname(monkeypatch) -> None:
    infra = _sample_infra()
    monkeypatch.setattr(preflight, "_local_addresses", lambda: set())
    monkeypatch.setattr(preflight.socket, "gethostname", lambda: "cp1.example.org")
    node = preflight._local_node(infra)
    assert node is not None and node.name == "cp1"


def test_local_node_is_none_on_a_separate_control_machine(monkeypatch) -> None:
    infra = _sample_infra()
    monkeypatch.setattr(preflight, "_local_addresses", lambda: {"192.0.2.99"})
    monkeypatch.setattr(preflight.socket, "gethostname", lambda: "workstation")
    assert preflight._local_node(infra) is None


def test_missing_tools_block_on_a_separate_control_machine(monkeypatch) -> None:
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: None)
    result = _tooling(None)
    assert {check.name for check in result.failures} == {
        "tool/git",
        "tool/helm",
        "tool/kubectl",
        "tool/curl",
    }


def test_missing_helm_kubectl_warn_on_a_self_hosted_control_plane(
    monkeypatch,
) -> None:
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: None)
    cp1 = _sample_infra().nodes["cp1"]
    result = _tooling(cp1)
    # git/curl are still missing on a fresh node, so only helm/kubectl are
    # tolerated here; assert the ones under test are warnings, not blockers.
    assert {check.name for check in result.warnings} == {"tool/helm", "tool/kubectl"}


def test_missing_helm_kubectl_block_on_a_worker_node(monkeypatch) -> None:
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: None)
    wk1 = _sample_infra().nodes["wk1"]
    result = _tooling(wk1)
    assert {check.name for check in result.failures} == {
        "tool/git",
        "tool/helm",
        "tool/kubectl",
        "tool/curl",
    }


def test_preflight_passes_on_a_fresh_self_hosted_control_plane(
    tmp_path, monkeypatch
) -> None:
    from infra import config, steps
    from infra.sh import Runner

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        infra = config.parse(
            {
                "cluster": {
                    "name": "t",
                    "kube_version": "1.35.1",
                    "api_address": "127.0.0.1",
                    "inventory_dir": str(tmp_path / "inv"),
                },
                "ssh": {
                    "user": "u",
                    "password": "p",
                    "port": server.getsockname()[1],
                },
                "nodes": {
                    "cp1": {
                        "address": "127.0.0.1",
                        "roles": ["control_plane", "etcd", "worker"],
                    }
                },
                "components": {},
                "kubernetes": {"network_plugin": "kube-ovn"},
            }
        )
        paths = steps.make_paths(infra, tmp_path / "gen")
        sh = Runner(base_env=paths.env())
        monkeypatch.setattr(preflight, "_local_addresses", lambda: {"127.0.0.1"})
        monkeypatch.setattr(
            preflight.shutil,
            "which",
            lambda tool: None if tool in ("helm", "kubectl") else f"/usr/bin/{tool}",
        )
        result = preflight.run(infra, paths, sh)
    finally:
        server.close()

    assert result.failures == []
    assert "control-node" in {check.name for check in result.checks}
    assert {"tool/helm", "tool/kubectl"} <= {
        check.name for check in result.warnings
    }
