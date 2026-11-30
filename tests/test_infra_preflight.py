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
