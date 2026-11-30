"""`infra/cli.py`: exit codes, the dry-run surface and the two interlocks.

The interlocks are the point of this file:

* a config marked ``protected: true`` (the live cluster) cannot be applied to;
* ``--only`` with an unknown step fails before anything runs;
* ``--dry-run`` prints every command and executes none.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from infra import cli

CLUSTERS = Path(__file__).parent.parent / "infra" / "clusters"


def write_config(tmp_path: Path, source: str = "ka6g-lab.yaml", **overrides) -> Path:
    doc = yaml.safe_load((CLUSTERS / source).read_text(encoding="utf-8"))
    doc["cluster"]["inventory_dir"] = str(tmp_path / "inventory")
    for key, value in overrides.items():
        doc["cluster"][key] = value
    target = tmp_path / "cluster.yaml"
    target.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return target


# --------------------------------------------------------------------------- #
# validate
# --------------------------------------------------------------------------- #


def test_validate_lab(capsys) -> None:
    assert cli.main(["validate", "-c", str(CLUSTERS / "ka6g-lab.yaml")]) == 0
    out = capsys.readouterr().out
    assert "ka6g-lab" in out and "kubernetes 1.35.1" in out


def test_validate_live_is_allowed_and_flagged(capsys) -> None:
    assert cli.main(["validate", "-c", str(CLUSTERS / "ka6g-live.yaml")]) == 0
    assert "protected" in capsys.readouterr().out


def test_missing_config_is_exit_2(tmp_path, capsys) -> None:
    assert cli.main(["validate", "-c", str(tmp_path / "absent.yaml")]) == 2
    assert "not found" in capsys.readouterr().err


def test_invalid_config_is_exit_2(tmp_path, capsys) -> None:
    path = write_config(tmp_path, kube_version="1.21.0")
    assert cli.main(["validate", "-c", str(path)]) == 2
    assert "not installable" in capsys.readouterr().err


def test_config_is_required(capsys) -> None:
    assert cli.main(["validate"]) == 2
    assert "--config is required" in capsys.readouterr().err


def test_config_before_the_subcommand_also_works() -> None:
    assert cli.main(["-c", str(CLUSTERS / "ka6g-lab.yaml"), "validate"]) == 0


# --------------------------------------------------------------------------- #
# Interlocks
# --------------------------------------------------------------------------- #


def test_apply_refuses_a_protected_cluster(capsys) -> None:
    assert cli.main(["apply", "-c", str(CLUSTERS / "ka6g-live.yaml"), "--yes"]) == 1
    assert "protected" in capsys.readouterr().err


def test_destroy_refuses_a_protected_cluster(capsys) -> None:
    assert cli.main(["destroy", "-c", str(CLUSTERS / "ka6g-live.yaml"), "--yes"]) == 1
    assert "protected" in capsys.readouterr().err


def test_preflight_fails_on_a_protected_cluster(capsys) -> None:
    assert cli.main(["preflight", "-c", str(CLUSTERS / "ka6g-live.yaml")]) == 3
    assert "cluster-protected" in capsys.readouterr().out


def test_unknown_only_step_is_exit_1(tmp_path, capsys) -> None:
    path = write_config(tmp_path)
    rc = cli.main(
        [
            "apply", "-c", str(path), "--out", str(tmp_path / "gen"),
            "--dry-run", "--yes", "--skip-preflight", "--only", "nope",
        ]
    )
    assert rc == 1
    assert "unknown step" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# Plan / render / apply
# --------------------------------------------------------------------------- #


def test_plan_is_read_only(tmp_path, capsys) -> None:
    path = write_config(tmp_path)
    rc = cli.main(["plan", "-c", str(path), "--offline"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "near_rt_ric" in out and "non_rt_ric" in out
    assert not (tmp_path / "inventory").exists()
    assert not (tmp_path / "gen").exists()


def test_plan_does_not_query_the_cluster(tmp_path, capsys) -> None:
    path = write_config(tmp_path)
    cli.main(["plan", "-c", str(path), "--offline"])
    assert "reads live state" in capsys.readouterr().out


def test_apply_dry_run_writes_artifacts_and_runs_nothing(tmp_path, capsys) -> None:
    path = write_config(tmp_path)
    rc = cli.main(
        [
            "apply", "-c", str(path), "--out", str(tmp_path / "gen"),
            "--dry-run", "--yes", "--skip-preflight",
        ]
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "DRY-RUN" in err
    # args, not a real cluster: no helm/kubectl that mutates anything
    assert "helm upgrade --install influxdb2" in err
    assert "ansible-playbook" in err

    inventory = tmp_path / "inventory"
    assert (inventory / "hosts.yaml").exists()
    assert (inventory / "group_vars/k8s_cluster/addons.yml").exists()
    assert (inventory / "credentials/kubeadm_certificate_key.creds").exists()
    assert (tmp_path / "gen" / "placement" / "desired.json").exists()


def test_apply_dry_run_does_not_touch_the_repository(tmp_path) -> None:
    root = Path(__file__).parent.parent
    # These are where a stray apply (no --out, default inventory_dir) would land.
    pollution = [root / "infra" / "generated" / "ka6g-lab", root / "k8s" / "inventory" / "ka6g-lab"]

    def snapshot() -> dict[Path, set[str]]:
        # A dry run may not create or delete anything here.  Comparing against
        # the pre-state rather than asserting absence keeps the check meaningful
        # on a checkout where a real `apply` has already written these trees.
        return {
            path: {str(entry) for entry in path.rglob("*")} if path.exists() else set()
            for path in pollution
        }

    before = snapshot()
    path = write_config(tmp_path)
    cli.main(
        [
            "apply", "-c", str(path), "--out", str(tmp_path / "gen"),
            "--dry-run", "--yes", "--skip-preflight",
        ]
    )
    assert snapshot() == before


def test_render_writes_both_trees(tmp_path, capsys) -> None:
    path = write_config(tmp_path)
    assert cli.main(["render", "-c", str(path), "--out", str(tmp_path / "gen")]) == 0
    assert (tmp_path / "inventory" / "hosts.yaml").exists()
    assert (tmp_path / "gen" / "chartmuseum" / "manifest.yaml").exists()
    assert (tmp_path / "gen" / "platform" / "ka6g-platform.yaml").exists()


def test_render_keeps_an_existing_certificate_key(tmp_path) -> None:
    path = write_config(tmp_path)
    key = tmp_path / "inventory" / "credentials" / "kubeadm_certificate_key.creds"
    key.parent.mkdir(parents=True)
    key.write_text("a" * 64 + "\n", encoding="utf-8")

    assert cli.main(["render", "-c", str(path), "--out", str(tmp_path / "gen")]) == 0
    assert key.read_text(encoding="utf-8").strip() == "a" * 64


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #


def test_status_without_a_cluster(tmp_path, capsys) -> None:
    path = write_config(tmp_path)
    assert cli.main(["status", "-c", str(path), "--out", str(tmp_path / "gen")]) == 0
    out = capsys.readouterr().out
    assert "no cluster reachable yet" in out
    api_address = yaml.safe_load(path.read_text(encoding="utf-8"))["cluster"][
        "api_address"
    ]
    assert f"http://{api_address}:32085" in out


@pytest.mark.parametrize(
    "command, code",
    [
        (["validate"], 0),
        (["preflight"], 3),
    ],
)
def test_exit_codes_are_stable(command: list[str], code: int) -> None:
    """`preflight` on the live config is refused; validate is always allowed."""
    assert cli.main([*command, "-c", str(CLUSTERS / "ka6g-live.yaml")]) == code
