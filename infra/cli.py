"""Command line entry point.

    python -m infra validate -c infra/clusters/ka6g-lab.yaml    # read-only
    python -m infra plan     -c infra/clusters/ka6g-lab.yaml    # read-only
    python -m infra render   -c infra/clusters/ka6g-lab.yaml    # write artifacts
    python -m infra preflight -c infra/clusters/ka6g-lab.yaml   # read-only
    python -m infra apply    -c infra/clusters/ka6g-lab.yaml    # build everything
    python -m infra status   -c infra/clusters/ka6g-lab.yaml    # read-only
    python -m infra destroy  -c infra/clusters/ka6g-lab.yaml    # tear down
    python -m infra kubeconfig -c infra/clusters/ka6g-lab.yaml  # re-fetch admin.conf

Exit codes: 0 success, 1 a step failed, 2 invalid config, 3 preflight failed.

`--config` has no default on purpose: this repository describes more than one
cluster, and "the installer picked the other one" is exactly the mistake the
whole scoping exists to prevent.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from . import config, preflight as preflight_mod, status as status_mod
from .config import Infra
from .errors import ConfigError, RenderError, StepError
from .render import render_all, write as write_render
from .sh import Runner
from .steps import (
    InstallPlan,
    build_destroy,
    build_install,
    execute,
    make_paths,
    outdir_default,
)

DEFAULT_CONFIG_GLOB = "infra/clusters/*.yaml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m infra",
        description="Build and install the ka6g platform described by a cluster config.",
        epilog=f"Cluster descriptions live in {DEFAULT_CONFIG_GLOB}.",
    )
    # Accepted on both sides of the subcommand: `infra -c X validate` and
    # `infra validate -c X` both work.  Subparsers use SUPPRESS as the default so
    # they never overwrite a value given before the subcommand.
    _add_global_options(parser, suppress=False)

    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str, **kwargs) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, **kwargs)
        _add_global_options(p, suppress=True)
        return p

    command("validate", "parse and validate the config, print a summary")

    p_plan = command("plan", "print the install plan (read-only)")
    p_plan.add_argument(
        "--offline",
        action="store_true",
        help="do not query the cluster (vLLM GPU model labels)",
    )

    p_render = command("render", "write the inventory and the values files")
    p_render.add_argument("--offline", action="store_true")

    command("preflight", "read-only checks before touching anything")

    p_apply = command("apply", "build the cluster and install the platform")
    p_apply.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p_apply.add_argument(
        "--only", action="append", metavar="STEP", help="run only these steps (repeatable)"
    )
    p_apply.add_argument("--skip-preflight", action="store_true")
    p_apply.add_argument("--dry-run", action="store_true", help="print commands only")

    p_destroy = command("destroy", "tear the platform down (reverse order)")
    p_destroy.add_argument("--yes", action="store_true")
    p_destroy.add_argument("--only", action="append", metavar="STEP")
    p_destroy.add_argument("--dry-run", action="store_true")
    p_destroy.add_argument(
        "--force",
        action="store_true",
        help="also delete data (vLLM namespaces) and run kubespray's reset.yml",
    )

    command("status", "report nodes, workloads and endpoints")

    command("kubeconfig", "re-fetch the admin kubeconfig from the control plane")

    return parser


def _add_global_options(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    default: Any = argparse.SUPPRESS if suppress else None
    parser.add_argument(
        "-c",
        "--config",
        default=default,
        help=f"cluster description (e.g. {DEFAULT_CONFIG_GLOB})",
    )
    parser.add_argument(
        "--out",
        default=default,
        help="where to write generated values and the kubeconfig "
        "(default: infra/generated/<cluster.name>)",
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    config_path = getattr(args, "config", None)
    if not config_path:
        print(
            f"error: -c/--config is required (e.g. -c {DEFAULT_CONFIG_GLOB})",
            file=sys.stderr,
        )
        return 2

    try:
        infra = config.load(config_path)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    out = getattr(args, "out", None)
    outdir = Path(out).expanduser().resolve() if out else outdir_default(infra)
    paths = make_paths(infra, outdir)
    sh = Runner(dry_run=getattr(args, "dry_run", False), base_env=paths.env())

    try:
        if args.command == "validate":
            return _validate(infra)
        if args.command == "plan":
            return _plan(infra, sh, paths, offline=args.offline)
        if args.command == "render":
            return _render(infra, sh, paths, offline=args.offline)
        if args.command == "preflight":
            return _preflight(infra, sh, paths)
        if args.command == "apply":
            return _apply(infra, sh, paths, args)
        if args.command == "destroy":
            return _destroy(infra, sh, paths, args)
        if args.command == "status":
            return _status(infra, sh)
        if args.command == "kubeconfig":
            return _kubeconfig(infra, sh, paths)
    except (ConfigError, RenderError, StepError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 0  # pragma: no cover - argparse rejects unknown commands


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def _validate(infra: Infra) -> int:
    print(f"config OK ({infra.source})")
    print(f"  cluster        {infra.cluster.name} (kubernetes {infra.cluster.kube_version})")
    print(f"  api            {infra.cluster.api_address}")
    print(f"  inventory      {infra.cluster.inventory_dir}")
    for node in infra.nodes.values():
        roles = ",".join(node.roles)
        gpu = " gpu" if node.gpu else ""
        print(f"  node           {node.name:<20} {node.address:<16} {roles}{gpu}")
    print(f"  registry       {infra.registry_endpoint}")
    for name in infra.enabled:
        print(f"  component      {name}")
    if infra.cluster.protected:
        print("  protected      apply/destroy refuse this config")
    for warning in infra.warnings:
        print(f"warning: {warning}")
    return 0


def _plan(infra: Infra, sh: Runner, paths, *, offline: bool) -> int:
    rendered, desired = _prepare(infra, sh, paths, offline=offline)
    plan = build_install(infra, desired, paths)

    print(f"cluster {infra.cluster.name}: {len(plan.steps)} step(s)")
    print(f"\nartifacts ({len(rendered.paths())}):")
    for path in rendered.paths():
        print(f"  {path}")
    print()
    _print_steps(plan)
    for warning in plan.warnings:
        print(f"warning: {warning}")
    return 0


def _render(infra: Infra, sh: Runner, paths, *, offline: bool) -> int:
    rendered, _ = _prepare(infra, sh, paths, offline=offline)
    written = write_render(
        rendered,
        inventory_dir=paths.inventory,
        outdir=paths.generated,
        source=_source(infra),
    )
    print(f"wrote {len(written)} file(s)")
    print(f"  inventory: {paths.inventory}")
    print(f"  generated: {paths.generated}")
    return 0


def _preflight(infra: Infra, sh: Runner, paths) -> int:
    result = preflight_mod.run(infra, paths, sh)
    rc = preflight_mod.report(result)
    return 0 if rc == 0 else 3


def _apply(infra: Infra, sh: Runner, paths, args) -> int:
    _refuse_if_protected(infra)

    if not args.skip_preflight:
        result = preflight_mod.run(infra, paths, sh)
        if preflight_mod.report(result) != 0:
            print("preflight failed: refusing to touch the cluster", file=sys.stderr)
            return 3

    rendered, desired = _prepare(infra, sh, paths, offline=False)
    write_render(
        rendered,
        inventory_dir=paths.inventory,
        outdir=paths.generated,
        source=_source(infra),
    )
    plan = build_install(infra, desired, paths)
    execute(sh, plan, confirm=not args.yes, only=args.only)
    return 0


def _destroy(infra: Infra, sh: Runner, paths, args) -> int:
    _refuse_if_protected(infra)
    plan = build_destroy(infra, paths, force=args.force)
    print("Teardown plan (reverse order; namespaces and PVCs that hold data are kept)")
    _print_steps(plan)
    execute(sh, plan, confirm=not args.yes, only=args.only)
    return 0


def _status(infra: Infra, sh: Runner) -> int:
    print(f"cluster {infra.cluster.name} ({infra.cluster.api_address})\n")

    rows = status_mod.node_rows(sh)
    if rows:
        _print_table([["node", "status", "version", "gpu", "placement"]] + rows)
    else:
        print("no cluster reachable yet (run `apply`)\n")

    rendered, desired = _prepare(infra, sh, paths=None, offline=False)
    workloads = status_mod.workload_rows(sh, desired)
    if workloads:
        print()
        _print_table([["component", "workload", "ready"]] + workloads)

    print("\nendpoints:")
    for label, url in status_mod.endpoints(infra):
        print(f"  {label:<24} {url}")
    return 0


def _kubeconfig(infra: Infra, sh: Runner, paths) -> int:
    from . import ssh

    path = ssh.fetch_admin_conf(sh, infra, paths.generated, paths.inventory)
    if not sh.dry_run:
        ssh.retarget_kubeconfig(
            path,
            infra.cluster.name,
            f"https://{infra.cluster.api_address}:6443",
            origin=infra.control_plane.name,
        )
        print(f"kubeconfig: {path} (context {infra.cluster.name})")
    return 0


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _prepare(
    infra: Infra, sh: Runner, paths, *, offline: bool
) -> tuple[Any, dict]:
    """Render everything in memory; return it plus the placement document."""
    models = _gpu_models(infra, sh, paths, offline=offline)
    rendered = render_all(infra, gpu_models=models or None)
    desired = rendered.generated["placement/desired.json"]
    return rendered, desired


def _gpu_models(infra: Infra, sh: Runner, paths, *, offline: bool) -> dict[str, str]:
    """``gpuModels`` per instance: from the config, else from the live node label."""
    models: dict[str, str] = {}
    if not infra.components.vllm:
        return models
    for instance in infra.components.vllm:
        if instance.gpu_model:
            models[instance.name] = instance.gpu_model
            continue
        if offline or paths is None or sh.dry_run or not paths.kubeconfig.exists():
            continue  # renderer raises a clear error when nothing was resolved
        for node in instance.nodes:
            out = sh.capture(
                [
                    "kubectl",
                    "get",
                    "node",
                    node,
                    "-o",
                    "jsonpath={.metadata.labels.nvidia\\.com/gpu\\.product}",
                ],
                check=False,
            )
            if out.strip():
                models[instance.name] = out.strip()
                break
    return models


def _source(infra: Infra) -> str | None:
    return str(infra.source) if infra.source else None


def _refuse_if_protected(infra: Infra) -> None:
    if not infra.cluster.protected:
        return
    raise StepError(
        f"cluster {infra.cluster.name!r} is marked `protected: true` in "
        f"{infra.source or 'the config'}: apply and destroy refuse it. "
        "validate/plan/render/preflight/status still work."
    )


def _print_steps(plan: InstallPlan) -> None:
    for index, step in enumerate(plan.steps, start=1):
        annotate = " (reads live state)" if step.action is not None else ""
        print(f"  {index}. {step.name}: {step.title}{annotate}")
        if step.warning:
            print(f"       ! {step.warning}")
        for command in step.commands:
            print(f"     - {command.printable()}")
            if command.note:
                print(f"       # {command.note}")


def _print_table(rows: list[list[str]]) -> None:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  " + "  ".join(cell.ljust(width) for cell, width in zip(row, widths)))
        if all(cell in {"node", "component"} for cell in row[:1]):
            print("  " + "  ".join("-" * width for width in widths))
