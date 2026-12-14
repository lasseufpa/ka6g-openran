from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from runner import addressing, config
from runner.errors import StepError
from runner.images import ensure_images, image_builds
from runner.render import xapps as xapps_render
from runner.steps import build_deploy
from tests.conftest import reference_config


class FakeRunner:
    dry_run = False

    def __init__(self, *, manifest_returncode: int, stderr: str = "") -> None:
        self.manifest_returncode = manifest_returncode
        self.stderr = stderr
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, **kwargs):
        command = tuple(argv)
        self.commands.append(command)
        if command[:3] == ("docker", "manifest", "inspect"):
            return subprocess.CompletedProcess(
                command,
                self.manifest_returncode,
                stdout="",
                stderr=self.stderr,
            )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


def _plan(raw=None):
    return addressing.build(config.parse(raw or reference_config()))


def test_image_step_precedes_every_workload_step(tmp_path) -> None:
    plan = _plan()
    names = build_deploy(
        plan,
        tmp_path,
        descriptors=xapps_render.render(plan),
    ).step_names()

    assert names[0] == "images"
    assert names.index("images") < names.index("transport")


def test_only_scenario_enabled_images_are_included() -> None:
    raw = reference_config()
    raw["argo"]["enabled"] = False
    raw["xapps"] = []
    # The reference scenario deploys a real radio, whose images are built from
    # the vendored OCUDU sources. Turn that off to isolate the other images.
    raw["ocudu"] = {"build": "never"}

    assert image_builds(_plan(raw)) == ()

    raw["nori"] = {"enabled": True, "node": "worker-1"}
    builds = image_builds(_plan(raw))
    assert [image.reference.rsplit("/", 1)[-1] for image in builds] == ["nori:latest"]


def test_present_registry_manifests_are_not_rebuilt_or_pushed(capsys) -> None:
    sh = FakeRunner(manifest_returncode=0)

    ensure_images(_plan(), sh)

    docker_commands = [command for command in sh.commands if command[0] == "docker"]
    assert all(
        command[:3] == ("docker", "manifest", "inspect")
        for command in docker_commands
    )
    assert "already in registry, skipping:" in capsys.readouterr().out


def test_missing_images_are_built_and_pushed() -> None:
    sh = FakeRunner(manifest_returncode=1, stderr="no such manifest")

    ensure_images(_plan(), sh)

    builds = [command for command in sh.commands if command[:2] == ("docker", "build")]
    pushes = [command for command in sh.commands if command[:2] == ("docker", "push")]
    assert len(builds) == len(image_builds(_plan()))
    assert len(pushes) == len(image_builds(_plan()))
    assert all(push[2] == build[build.index("--tag") + 1] for build, push in zip(builds, pushes))


def test_registry_errors_are_not_mistaken_for_missing_images() -> None:
    sh = FakeRunner(manifest_returncode=1, stderr="unauthorized: authentication required")

    with pytest.raises(StepError, match="could not check registry image"):
        ensure_images(_plan(), sh)

    docker_commands = [command for command in sh.commands if command[0] == "docker"]
    assert len(docker_commands) == 1
    assert docker_commands[0][:3] == ("docker", "manifest", "inspect")
