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
