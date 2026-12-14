from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from runner import addressing, config
from runner.errors import StepError
from runner.images import ensure_images, image_builds
from runner.render import xapps as xapps_render
from runner.steps import build_deploy
from tests.conftest import NETCONF_COMMIT, O1_ADAPTER_COMMIT, reference_config


class FakeRunner:
    dry_run = False

    def __init__(
        self,
        *,
        manifest_returncode: int,
        stderr: str = "",
        source_returncode: int = 0,
        tags: str = "release_26_10\n",
    ) -> None:
        self.manifest_returncode = manifest_returncode
        self.stderr = stderr
        self.source_returncode = source_returncode
        self.tags = tags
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
        if len(command) > 4 and command[0] == "git" and command[3] == "rev-parse":
            return subprocess.CompletedProcess(
                command,
                self.source_returncode,
                stdout=("deadbeef" * 5) if self.source_returncode == 0 else "",
                stderr="unknown revision" if self.source_returncode else "",
            )
        if len(command) > 3 and command[0] == "git" and command[3] == "tag":
            return subprocess.CompletedProcess(command, 0, stdout=self.tags, stderr="")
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
    raw["gnbs"][0]["ocudu"]["build"] = "never"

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


def _only_ocudu_config():
    raw = reference_config()
    raw["argo"]["enabled"] = False
    raw["xapps"] = []
    return raw


def test_ocudu_images_are_tagged_from_each_component_source() -> None:
    builds = image_builds(_plan(_only_ocudu_config()))
    by_repo = {build.reference.rsplit(":", 1)[0]: build for build in builds}

    gnb = by_repo["192.0.2.10:32000/ocudu/ocudu/gnb"]
    assert gnb.reference.endswith(":release_26_10")
    assert "COMPONENT=gnb" in gnb.build_args
    assert any(arg.startswith("MARCH=") for arg in gnb.build_args)

    adapter = by_repo["192.0.2.10:32000/ocudu/o1_adapter"]
    assert adapter.reference.endswith(":" + O1_ADAPTER_COMMIT)
    assert adapter.build_args == ()
    assert adapter.target is None

    netconf = by_repo["192.0.2.10:32000/ocudu/netconf"]
    assert netconf.reference.endswith(":" + NETCONF_COMMIT)


def test_a_missing_image_with_unknown_source_tag_is_not_built() -> None:
    sh = FakeRunner(
        manifest_returncode=1,
        stderr="no such manifest",
        source_returncode=1,
        tags="release_25_10\n",
    )

    with pytest.raises(StepError, match="not found"):
        ensure_images(_plan(_only_ocudu_config()), sh)

    assert not any(command[:2] == ("docker", "build") for command in sh.commands)
    resolve = next(
        command
        for command in sh.commands
        if len(command) > 4 and command[0] == "git" and command[3] == "rev-parse"
    )
    assert "refs/tags/release_26_10^{commit}" in resolve

