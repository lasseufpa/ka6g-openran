"""Command line entry point.

    python -m runner plan        # read-only: what would be deployed, and where
    python -m runner render      # write the generated values/NADs/topology
    python -m runner preflight   # read-only: is the config valid for THIS cluster
    python -m runner apply       # converge the cluster to testbed.yaml
    python -m runner status      # what Argo says about the deployment
    python -m runner destroy     # tear the deployment down (reverse order)
    python -m runner destroy-all # tear down EVERY scenario, whatever --config

Exit codes: 0 success, 1 a step failed, 2 invalid config, 3 preflight failed.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import tempfile
from pathlib import Path

from . import addressing, config, discover, o1 as o1_mod, preflight, status
from .errors import ConfigError, RenderError, StepError
from .images import ensure_images
from .render import render_all, write
from .sh import Runner
from .steps import build_deploy, build_destroy, build_destroy_all, execute, outdir_default

DEFAULT_CONFIG = "testbed.yaml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m runner",
        description="Deploy the ka6g mobile network described by testbed.yaml.",
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=f"testbed description (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="where to write generated values (default: runner/generated)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="parse and validate the config, print the plan summary")

    p_plan = sub.add_parser("plan", help="print the deployment plan (read-only)")
    p_plan.add_argument(
        "--offline",
        action="store_true",
        help="do not query the cluster (E2 terminator address / InfluxDB endpoint)",
    )

    sub.add_parser("render", help="write the generated artifacts and exit")

    p_pre = sub.add_parser("preflight", help="read-only checks against the cluster")
    p_pre.add_argument("--offline", action="store_true", help="skip cluster queries")

    p_apply = sub.add_parser("apply", help="converge the cluster to the config")
    p_apply.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p_apply.add_argument(
        "--only", action="append", metavar="STEP", help="run only these steps (repeatable)"
    )
    p_apply.add_argument("--skip-preflight", action="store_true")
    p_apply.add_argument(
        "--dry-run", action="store_true", help="print commands without running them"
    )

    p_images = sub.add_parser(
        "images", help="build and push scenario images missing from the registry"
    )
    p_images.add_argument(
        "--dry-run", action="store_true", help="print image checks/build/push commands"
    )

    p_destroy = sub.add_parser("destroy", help="tear the deployment down")
    p_destroy.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p_destroy.add_argument(
        "--only", action="append", metavar="STEP", help="run only these steps (repeatable)"
    )
    p_destroy.add_argument(
        "--dry-run", action="store_true", help="print commands without running them"
    )

    # Unlike `destroy`, this one is deliberately NOT scoped to --config: the
    # objects that are live were created by SOME scenario, and a scenario switch
    # is exactly the case where the file you pass no longer describes them (the
    # gNB shape, the transport, the simulated fleets, the xApps and the rApp all
    # differ between scenarios).
    p_destroy_all = sub.add_parser(
        "destroy-all",
        help="tear down EVERY scenario this repository defines, whatever --config names",
    )
    p_destroy_all.add_argument(
        "--yes", action="store_true", help="do not ask for confirmation"
    )
    p_destroy_all.add_argument(
        "--only", action="append", metavar="STEP", help="run only these steps (repeatable)"
    )
    p_destroy_all.add_argument(
        "--dry-run", action="store_true", help="print commands without running them"
    )

    p_status = sub.add_parser("status", help="report the Argo verdicts")
    p_status.add_argument(
        "--settle",
        action="store_true",
        help="submit one extra Workflow to get a fresh verdict",
    )
    p_status.add_argument("--write", action="store_true", help="submit with dryRun=false")

    # Two read-only helpers for the xApp repos' own scripts (update.sh).  They
    # exist so a repository that builds an image does not have to hardcode this
    # testbed's registry and InfluxDB: both are properties of the config.
    sub.add_parser(
        "registry", help="print cluster.registry from the config (for docker tag/push)"
    )
    p_desc = sub.add_parser(
        "descriptor",
        help="print one xApp descriptor with the registry and platform endpoints patched",
    )
    p_desc.add_argument("xapp", help="xApp id as written in the config (e.g. kpm, ccc)")

    # O1: register the OCUDU gNB functions with the SMO's call-home server, so
    # they may connect without being refused as "unlisted devices".  `apply`
    # runs `register` as a step; the command exists on its own so the result can
    # be inspected (`status`) without re-applying anything.
    p_o1 = sub.add_parser("o1", help="register the gNB functions with the SMO (O1)")
    p_o1.add_argument(
        "action",
        choices=("register", "status", "deregister", "hostkeys"),
        nargs="?",
        default="register",
        help="register (default) | status | deregister | hostkeys",
    )
    p_o1.add_argument(
        "--all",
        action="store_true",
        help="deregister every ocudu- authorisation, not just this config's "
        "(for destroy-all)",
    )
    p_o1.add_argument(
        "--dry-run", action="store_true", help="print what would change"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        testbed = config.load(args.config)
        plan = addressing.build(testbed)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    # Absolute, always: some steps run with a chart directory as cwd (the
    # Mininet helm call does), so a relative --out would resolve against the
    # wrong directory and helm would fail on a values file that does exist.
    outdir = Path(args.out).expanduser().resolve() if args.out else outdir_default()
    sh = Runner(dry_run=getattr(args, "dry_run", False))

    try:
        if args.command == "validate":
            return _validate(plan)
        if args.command == "plan":
            return _plan(plan, sh, offline=args.offline)
        if args.command == "render":
            return _render(plan, sh, outdir)
        if args.command == "preflight":
            return _preflight(plan, sh)
        if args.command == "apply":
            return _apply(plan, sh, outdir, args)
        if args.command == "destroy":
            return _destroy(plan, sh, args, outdir)
        if args.command == "destroy-all":
            return _destroy_all(plan, sh, args, outdir)
        if args.command == "status":
            return _status(sh, args)
        if args.command == "images":
            ensure_images(plan, sh)
            return 0
        if args.command == "registry":
            print(plan.testbed.cluster.registry)
            return 0
        if args.command == "descriptor":
            return _descriptor(plan, sh, args.xapp)
        if args.command == "o1":
            return _o1(plan, sh, args)
    except (ConfigError, RenderError, StepError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 0  # pragma: no cover - argparse rejects unknown commands


# --------------------------------------------------------------------------- //
# commands
# --------------------------------------------------------------------------- #


def _validate(plan) -> int:
    testbed = plan.testbed
    print(f"config OK: {testbed.source or '<memory>'}")
    print(f"  pairs: {len(plan.pairs)}")
    for pair in plan.pairs:
        gnb, core = pair.pair.gnb, pair.pair.core
        print(
            f"    {gnb.id} -> {core.id}: {gnb.namespace}/{core.namespace} "
            f"on node {gnb.node}"
        )
        # The three selectors are the ones a future scenario will change, so
        # `validate` names them rather than leaving them implicit.  A simulated
        # gNB has no radio hardware at all, so naming a frontend for it would
        # suggest one exists.
        if gnb.simulated:
            print(f"      {gnb.kind.value} / {gnb.split.value} / no radio (simulated)")
        else:
            print(
                f"      {gnb.kind.value} / {gnb.split.value} / "
                f"{gnb.radio.frontend.value} radio"
            )
        # A split gNB runs its functions on three hosts, so name them: the
        # placement is the point of the mode, and a wrong one is otherwise only
        # visible in the rendered values.
        if gnb.is_split:
            print(
                f"      placement: CU-CP {gnb.cu_cp_node} / CU-UP {gnb.cu_up_node} "
                f"/ DU {gnb.du_node}"
            )
        # Where each plane enters the emulated network (or that it does not).
        print(
            f"      N2 via {pair.n2_switch or 'direct'}, "
            f"N3 via {pair.n3_switch or 'direct'}"
        )
        if pair.ue_count:
            print(
                f"      simulated UEs: {pair.ue_start_imsi} x{pair.ue_count} "
                f"({pair.ue_pod_size} per pod)"
            )
    if testbed.rapps:
        print(
            f"    rApps: {', '.join(testbed.rapps)} "
            f"(rAppManager in the non-Rt RIC namespace)"
        )
    for core_plan in plan.cores:
        print(
            f"    core {core_plan.core.id}: AMF via "
            f"{core_plan.amf_switch or 'direct'}, UPF via "
            f"{core_plan.upf_switch or 'direct'}"
            + (
                f", subscriber range {core_plan.sim_ue_start_imsi} "
                f"x{core_plan.sim_ue_count}"
                if core_plan.sim_ue_count
                else ""
            )
        )
    for warning in testbed.warnings:
        print(f"  warning: {warning}")
    return 0


def _plan(plan, sh: Runner, *, offline: bool) -> int:
    testbed = plan.testbed
    _print_header(plan)

    print("\nAddress plan")
    rows = [["unit", "role", "address", "namespace"]] + addressing.describe(plan)
    _print_table(rows)

    tmp = Path(tempfile.mkdtemp(prefix="ka6g-plan-"))
    e2term, e2port, influx = (None, preflight.E2TERM_PORT, None) if offline else _resolve_runtime(plan, sh)
    rapp_url = None if offline else _rappmanager_url(plan, sh)
    rendered = render_all(
        plan, e2term_addr=e2term, e2term_port=e2port, influx=influx
    )
    write(rendered, tmp)

    print(f"\nArtifacts that would be written to {outdir_default()}")
    for path in sorted(rendered):
        print(f"  {path}")

    deploy = build_deploy(
        plan,
        tmp,
        e2term_addr=e2term,
        e2term_port=e2port,
        descriptors=rendered.get("xapps/descriptors.json"),
        rapps_manifest=rendered.get("rapps/manifest.json"),
        rappmanager_url=rapp_url,
    )
    print("\nSteps")
    _print_steps(deploy)
    for warning in deploy.warnings:
        print(f"  warning: {warning}")
    for warning in testbed.warnings:
        print(f"  warning: {warning}")
    print(f"\n(generated files for this preview: {tmp})")
    return 0


def _render(plan, sh: Runner, outdir: Path) -> int:
    e2term, e2port, influx = _resolve_runtime(plan, sh)
    rendered = render_all(
        plan, e2term_addr=e2term, e2term_port=e2port, influx=influx
    )
    written = write(rendered, outdir)
    print(f"rendered {len(written)} file(s) under {outdir}")
    for path in written:
        print(f"  {path.relative_to(outdir)}")
    return 0


def _o1(plan, sh: Runner, args) -> int:
    """Register / inspect / remove the gNB functions' O1 authorisations.

    `apply` runs the `register` action as a step; this exists on its own so the
    result can be checked (`status`) or removed (`deregister`) without touching
    anything else on the testbed.

    The endpoint is resolved from the cluster, so a testbed without the SMO is
    a skip (register/deregister) rather than an error -- but `status` was asked
    a question and answers it.

    `hostkeys` is different: it needs no SMO at all. It creates the per-function
    host-key Secrets, which the chart mounts into the O1 sidecars, so it runs as
    a step BEFORE the radios are installed.
    """
    if args.action == "hostkeys":
        for device in o1_mod.devices(plan):
            o1_mod.ensure_host_keys(sh, device)
        return 0

    target = o1_mod.target(sh)
    if target is None:
        message = (
            f"no SMO in this cluster ({o1_mod.SMO_NAMESPACE}/"
            f"{o1_mod.SDNC_SERVICE} not found)"
        )
        if args.action == "status":
            print(f"error: {message}", file=sys.stderr)
            return 2
        print(f"o1: {message} — skipping {args.action}", file=sys.stderr)
        return 0
    if args.action == "status":
        return o1_mod.status(plan, sh, target)
    if args.action == "deregister":
        o1_mod.deregister(plan, sh, target, everything=args.all)
        return 0
    o1_mod.register(plan, sh, target)
    return 0


def _descriptor(plan, sh: Runner, xapp: str) -> int:
    """Print one xApp descriptor, patched like the deploy path patches it.

    Same renderer the `xapps` step uses, so an image built and installed by hand
    from the xApp repo lands on the same registry and reports the same InfluxDB
    as the one the runner installs.  The alternative -- patching the JSON in
    each repo with sed -- drifts the first time a field is renamed.
    """
    from .render import xapps as xapps_render

    influx = _try_influx(sh, plan.testbed.cluster.influx_bucket)
    rendered = xapps_render.render(plan, influx=influx)
    entry = rendered.get(xapp)
    if entry is None:
        # The xApp repositories' own scripts know their image name
        # ("hw-python"), not this config's shorthand id ("kpm").
        by_name = [item for item in rendered.values() if item["name"] == xapp]
        if len(by_name) == 1:
            entry = by_name[0]
    if entry is None:
        pairs = ", ".join(f"{key} ({item['name']})" for key, item in rendered.items())
        print(
            f"error: no xApp {xapp!r} in this config; enabled: {pairs or 'none'}",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(entry["document"], indent=2))
    return 0


def _preflight(plan, sh: Runner) -> int:
    result = preflight.run(plan, sh)
    print("Preflight (read-only)")
    rc = preflight.report(result)
    if result.e2term_addr:
        print(
            f"\n  E2 terminator (derived): "
            f"{result.e2term_addr}:{result.e2term_port}"
        )
    return 0 if rc == 0 else 3


def _apply(plan, sh: Runner, outdir: Path, args) -> int:
    if not args.skip_preflight:
        result = preflight.run(plan, sh)
        print("Preflight (read-only)")
        preflight.report(result)
        if result.failures:
            print(
                "\npreflight failed: refusing to touch the cluster. "
                "Fix the items marked FAIL, or use --skip-preflight.",
                file=sys.stderr,
            )
            return 3
        e2term = result.e2term_addr
        e2port = result.e2term_port
        influx = _try_influx(sh, plan.testbed.cluster.influx_bucket)
    else:
        e2term, e2port, influx = _resolve_runtime(plan, sh)

    rendered = render_all(
        plan, e2term_addr=e2term, e2term_port=e2port, influx=influx
    )
    write(rendered, outdir)
    print(f"\nrendered {len(rendered)} file(s) under {outdir}")

    deploy = build_deploy(
        plan,
        outdir,
        e2term_addr=e2term,
        e2term_port=e2port,
        descriptors=rendered.get("xapps/descriptors.json"),
        rapps_manifest=rendered.get("rapps/manifest.json"),
        rappmanager_url=_rappmanager_url(plan, sh),
    )
    for warning in deploy.warnings:
        print(f"warning: {warning}")
    execute(deploy, sh, only=args.only, confirm=not args.yes)
    print("\ndone")
    return 0


def _destroy(plan, sh: Runner, args, outdir: Path) -> int:
    deploy = build_destroy(plan, outdir, rappmanager_url=_rappmanager_url(plan, sh))
    print("Teardown plan (reverse order; namespaces and PVCs that hold data are kept)")
    _print_steps(deploy)
    execute(deploy, sh, only=args.only, confirm=not args.yes)
    print("\ndone")
    return 0


def _destroy_all(plan, sh: Runner, args, outdir: Path) -> int:
    # The inventory is read from the cluster, not from a file: a scenario that
    # was edited or deleted after it was applied is named by nothing else.
    # Those reads are strictly read-only, so they run for real even under
    # --dry-run -- a plan built from skipped queries would be empty and look
    # like "nothing to do".
    reader = Runner(dry_run=False, verbose=False)
    node_port, _detail = preflight.resolve_rappmanager(reader)
    rappmanager_url = (
        f"http://{plan.testbed.cluster.access_ip}:{node_port}" if node_port else None
    )
    found = discover.inventory(reader, rappmanager_url)

    print("What is deployed right now (read from the cluster, no config involved):")
    lines = list(discover.describe(found))
    if not lines:
        print("  nothing — no runner release, labelled object, gNB NAD or rApp")
    for line in lines:
        print(f"  {line}")

    deploy = build_destroy_all(
        found,
        rappmanager_url=rappmanager_url,
        config_path=plan.testbed.source,
    )
    print(
        "\nTeardown plan for all of it (reverse order; namespaces and PVCs that "
        "hold data are kept)"
    )
    _print_steps(deploy)
    execute(deploy, sh, only=args.only, confirm=not args.yes)
    print("\ndone")
    return 0


def _status(sh: Runner, args) -> int:
    if args.settle:
        status.submit_once(sh, dry_run=not args.write)
    rows = [["workflow", "phase", "started", "finished"]]
    for workflow in status.workflows(sh):
        rows.append([workflow.name, workflow.phase, workflow.started, workflow.finished])
    if len(rows) == 1:
        print("No workflows found in the argo namespace.")
    else:
        _print_table(rows)
    cron = status.cron_state(sh)
    if cron is None:
        print("\nreconcile CronWorkflow: not installed")
    else:
        state = "suspended" if cron.suspended else "active"
        last = f", last tick {cron.last_schedule}" if cron.last_schedule else ""
        print(f"\nreconcile CronWorkflow: {state} every '{cron.schedule}'{last}")
    return 0


# --------------------------------------------------------------------------- //
# helpers
# --------------------------------------------------------------------------- #


def _resolve_runtime(plan, sh: Runner):
    """E2 terminator (address and port) and InfluxDB endpoint, or Nones.

    Both E2 values come from the RIC Service: a reinstall moved the SCTP port
    from 36421 to 36422 on this testbed, and the gNB would have dialled the old
    one and never connected.
    """
    from .observability import resolve as resolve_influx

    e2term, e2port = preflight.resolve_e2term(sh)
    if not e2term:
        print(
            "warning: RIC E2 terminator Service not found; the datastore will keep "
            "the E2 address it was written with",
            file=sys.stderr,
        )
    influx = _try_influx(sh, plan.testbed.cluster.influx_bucket)
    return e2term, e2port, influx


def _try_influx(sh: Runner, bucket: str | None = None):
    from .observability import resolve as resolve_influx

    try:
        return resolve_influx(sh, bucket=bucket)
    except ConfigError as exc:
        print(f"warning: {exc}", file=sys.stderr)
        return None


def _rappmanager_url(plan, sh: Runner) -> str | None:
    """The rAppManager endpoint on this cluster, or ``None``.

    Read-only and only when an rApp is enabled.  When it cannot be resolved the
    step falls back to ``rappctl``'s own discovery, so the run degrades to the
    tool's behaviour rather than failing here.
    """
    if not plan.testbed.rapps:
        return None
    node_port, detail = preflight.resolve_rappmanager(sh)
    if node_port is None:
        print(
            f"warning: rAppManager endpoint not resolved ({detail}); rappctl will "
            f"try its own Service discovery",
            file=sys.stderr,
        )
        return None
    return f"http://{plan.testbed.cluster.access_ip}:{node_port}"


def _print_header(plan) -> None:
    testbed = plan.testbed
    cluster = testbed.cluster
    print(f"Testbed: {testbed.source or '<memory>'}")
    print(f"  registry      : {cluster.registry}")
    print(f"  access IP     : {cluster.access_ip}")
    mode = (
        f"mininet ({testbed.transport.namespace}, {testbed.transport.topology})"
        if plan.uses_transport
        else "direct"
    )
    print(f"  transport     : {mode}")
    print(f"  xApps         : {', '.join(testbed.xapps) or 'none'}")
    print(f"  rApps         : {', '.join(testbed.rapps) or 'none'}")
    print(f"  Argo          : {'enabled' if testbed.argo_enabled else 'disabled'}")


def _print_steps(deploy) -> None:
    for index, step in enumerate(deploy.steps, start=1):
        print(f"\n  {index}. {step.name}: {step.title}")
        if step.warning:
            print(f"     WARNING: {step.warning}")
        for command in step.commands:
            prefix = ""
            if command.cwd:
                prefix += f"(cd {command.cwd}) "
            if command.env:
                prefix += " ".join(f"{k}={v}" for k, v in command.env.items()) + " "
            line = prefix + " ".join(shlex.quote(a) for a in command.printable_argv())
            print(f"     - {line}")
            if command.note:
                print(f"       # {command.note}")
            if command.ignore_failure:
                print("       # failure ignored")


def _print_table(rows: list[list[str]]) -> None:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for index, row in enumerate(rows):
        line = "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))
        print("  " + line.rstrip())
        if index == 0:
            print("  " + "  ".join("-" * width for width in widths))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
