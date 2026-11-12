"""CLI boundary: the one place where a user-typed path becomes a command.

The regression this pins: `--out runner/generated` (relative) used to be passed
through verbatim, and the Mininet step runs its `helm` call with the chart
directory as cwd -- so the values file it referenced resolved to a path that did
not exist and the *first* deploy step failed, after ONOS had already been
installed.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from runner import cli
from tests.conftest import reference_config


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "testbed.yaml"
    path.write_text(yaml.safe_dump(reference_config()), encoding="utf-8")
    return path


def test_relative_out_is_resolved_against_the_cwd(monkeypatch, tmp_path) -> None:
    seen: dict[str, Path] = {}

    def _fake_render(plan, sh, outdir: Path) -> int:
        seen["outdir"] = outdir
        return 0

    monkeypatch.setattr(cli, "_render", _fake_render)
    rc = cli.main(
        ["--config", str(_write_config(tmp_path)), "--out", "relative/out", "render"]
    )

    assert rc == 0
    assert seen["outdir"].is_absolute()
    assert seen["outdir"] == Path("relative/out").resolve()


def test_the_default_out_dir_is_already_absolute(monkeypatch, tmp_path) -> None:
    from runner.steps import outdir_default

    seen: dict[str, Path] = {}

    def _fake_render(plan, sh, outdir: Path) -> int:
        seen["outdir"] = outdir
        return 0

    monkeypatch.setattr(cli, "_render", _fake_render)
    rc = cli.main(["--config", str(_write_config(tmp_path)), "render"])

    assert rc == 0
    assert seen["outdir"] == outdir_default()
    assert seen["outdir"].is_absolute()


# --------------------------------------------------------------------------- #
# helpers the xApp repos' own scripts call
# --------------------------------------------------------------------------- #


def test_registry_prints_the_configured_value(monkeypatch, capsys, tmp_path) -> None:
    rc = cli.main(["--config", str(_write_config(tmp_path)), "registry"])

    assert rc == 0
    assert capsys.readouterr().out.strip() == "10.10.61.41:32000"


def test_descriptor_accepts_the_image_name_and_carries_the_registry(
    monkeypatch, capsys, tmp_path
) -> None:
    """`hw-python` (the repo's own name) as well as `kpm` (the config id)."""
    import json

    monkeypatch.setattr(cli, "_try_influx", lambda sh, bucket=None: None)
    rc = cli.main(
        ["--config", str(_write_config(tmp_path)), "descriptor", "hw-python"]
    )

    assert rc == 0
    document = json.loads(capsys.readouterr().out)
    assert document["name"] == "hw-python"
    assert document["containers"][0]["image"]["registry"] == "10.10.61.41:32000"


def test_descriptor_names_the_enabled_xapps_when_asked_for_an_unknown_one(
    monkeypatch, capsys, tmp_path
) -> None:
    monkeypatch.setattr(cli, "_try_influx", lambda sh, bucket=None: None)
    rc = cli.main(["--config", str(_write_config(tmp_path)), "descriptor", "nope"])

    assert rc == 2
    assert "kpm (hw-python)" in capsys.readouterr().err


def test_the_xapp_scripts_do_not_hardcode_the_registry() -> None:
    """A site-specific IP in an xApp repo breaks every other testbed."""
    root = Path(__file__).resolve().parents[1]
    scripts = [
        root / "xapps" / "kpm-python-xapp" / "update.sh",
        root / "xapps" / "ccc-python-x-app" / "update.sh",
    ]
    for script in scripts:
        text = script.read_text(encoding="utf-8")
        assert "10.10.61.41" not in text, f"{script}: registry is hardcoded"
        assert "testbed-env.sh" in text, f"{script}: does not source the helper"
        assert "testbed_registry" in text, f"{script}: does not ask for the registry"
