"""The per-function gNB gate: the decisions that can be isolated from a cluster.

`verify-gnb-function.sh` judges ONE OCUDU function (CU-CP, CU-UP or DU, or the
monolithic release) on the planes that function INITIATES. The part worth
testing without a cluster is the translation from `GNB_FUNCTION` to the
Deployment / container / log it must look at, plus the two invariants that make
the gate safe to drive remediation:

  * a function is never judged on a plane it only LISTENS for (a dead F1-C on
    the CU-CP means the DU is disconnected, and restarting the CU-CP would drop
    N2 for everyone);
  * an unknown role is refused instead of silently falling back to the
    monolithic expectations.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
GATE = REPO / "ops" / "scripts" / "verify-gnb-function.sh"
TEMPLATE = REPO / "ops" / "argo" / "workflowtemplate-ops.yaml"
REMEDIATE = REPO / "ops" / "scripts" / "remediate.sh"


def _resolve(function: str) -> tuple[int, str]:
    """Resolve one GNB_FUNCTION exactly as the loop does, without a cluster."""
    script = (
        f'. "{GATE}" 2>/dev/null\n'
        f'GNB_FUNCTION="{function}"\n'
        "_gnb_function_select || exit 3\n"
        'printf "%s|%s|%s|%s\\n" '
        '"$GNB_DEPLOY" "$GNB_ROLE" "$GNB_CONTAINER_NAME" "$GNB_LOG_FILE"'
    )
    done = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}
    )
    return done.returncode, done.stdout.strip()


def test_each_split_role_maps_to_its_own_deployment_and_container() -> None:
    assert _resolve("gnb1-cu-cp:cu_cp") == (
        0,
        "gnb1-cu-cp|cu_cp|ocudu-cu-cp|/var/log/ocudu/cu_cp.log",
    )
    assert _resolve("gnb1-cu-up:cu_up") == (
        0,
        "gnb1-cu-up|cu_up|ocudu-cu-up|/var/log/ocudu/cu_up.log",
    )
    # The DU writes a directory per process start: "auto" asks for it to be
    # resolved at run time, because an EMPTY value would be replaced by lib.sh's
    # monolithic default, which does not exist in the split image.
    assert _resolve("gnb1-du:du") == (0, "gnb1-du|du|ocudu-du|auto")


def test_the_monolithic_shape_is_one_function_of_the_same_gate() -> None:
    """`verify-gnb.sh` stays the hand-run tool; the loop uses this one for both."""
    assert _resolve("ocudu-gnb:monolithic") == (
        0,
        "ocudu-gnb|monolithic|ocudu-gnb|/var/log/ocudu/gnb.log",
    )


def test_an_unknown_role_is_refused() -> None:
    """A typo must not fall back to the monolithic expectations silently."""
    code, out = _resolve("gnb1-du:bogus")
    assert code != 0
    assert out == ""


def test_only_the_initiated_planes_are_judged() -> None:
    """The CU-CP's E1/F1-C listeners are evidence; the DU/CU-UP own them."""
    body = GATE.read_text(encoding="utf-8")
    # N2 is judged for the roles that terminate it towards the core...
    assert '"$GNB_ROLE" = "monolithic" ] || [ "$GNB_ROLE" = "cu_cp" ]' in body
    # ... E1 only for the CU-UP (the E1 initiator) ...
    assert '"$GNB_ROLE" = "cu_up"' in body
    # ... and F1-C only for the DU.
    assert '"$GNB_ROLE" = "du"' in body
    # On the CU-CP they are printed as evidence, explicitly not as a verdict.
    assert "listeners, evidence only" in body


def test_remediation_restarts_the_function_that_reported_the_plane() -> None:
    """`GNB_DEPLOY` is set from GNB_FUNCTION, so the restart follows the token."""
    body = REMEDIATE.read_text(encoding="utf-8")
    assert "gate:gnb|gate:gnb-n2|gate:gnb-e1|gate:gnb-f1c|gate:gnb-e2)" in body
    assert 'run "$NS_RAN:deploy:$GNB_DEPLOY"' in body
    # --auto walks the same list the loop gates, instead of assuming one release.
    assert "$(gnb_function_verdicts)" in body


def test_the_ru_verdict_is_report_only_and_never_restarts_the_gnb() -> None:
    """A missing O-RU uplink is not a DU/CU fault and must not bounce them."""
    body = REMEDIATE.read_text(encoding="utf-8")
    start = body.index("gate:ru)")
    arm = body[start : body.index(";;", start)]
    assert "EXIT_NEEDS_HUMAN" in arm
    assert 'run "$NS_RAN:deploy' not in arm
    # The host PTP verdict is report-only too: restarting the gNB cannot lock
    # the node clock.
    ptp_start = body.index("gate:ptp)")
    ptp_arm = body[ptp_start : body.index(";;", ptp_start)]
    assert "EXIT_NEEDS_HUMAN" in ptp_arm
    assert 'run "$NS_RAN:deploy' not in ptp_arm

    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    gnb_unit = next(
        t for t in template["spec"]["templates"] if t["name"] == "gnb-unit"
    )
    steps = gnb_unit["steps"]
    fix = next(s for group in steps for s in group if s["name"] == "fix")
    settle = next(s for group in steps for s in group if s["name"] == "settle")
    assert "!= 'gate:ru'" in fix["when"]
    assert "!= 'gate:ru'" in settle["when"]


def test_the_loop_runs_one_gate_per_function() -> None:
    template = TEMPLATE.read_text(encoding="utf-8")
    # The chain fans out over the functions the stack item carries.
    assert 'withParam: "{{inputs.parameters.gnbFunctions}}"' in template
    # The unit gate is the per-function script, and the verdict it just produced
    # is what remediation acts on (not --auto, which would ask every layer).
    assert "- {name: script, value: verify-gnb-function.sh}" in template
    assert '- {name: verdict, value: "{{steps.check.outputs.parameters.verdict}}"}' in template


def test_the_final_assertion_keeps_its_summary_output() -> None:
    """`/out/summary` is the only evidence left once podGC deletes the pods.

    Adding an input parameter here once ate this block, and every later failed
    run became undiagnosable: the Workflow object is what survives.
    """
    document = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert_healthy = next(
        t for t in document["spec"]["templates"] if t["name"] == "assert-healthy"
    )
    summary = assert_healthy["outputs"]["parameters"][0]
    assert summary["name"] == "summary"
    assert summary["valueFrom"]["path"] == "/out/summary"

    # The rows are built from the rendered list, one verify-gnb-function.sh per
    # function, with GNB_FUNCTION set for just that invocation.
    body = assert_healthy["container"]["args"][0]
    assert "verify-gnb-function.sh@" in body
    assert 'GNB_FUNCTION="$gnb_fn"' in body
    # Report-only gate:ru and gate:ptp must exit with their summary before
    # retrying until the workflow deadline swallows the diagnostic.
    assert (
        'gate:ru|gate:ptp|gate:ptp-deps) rc=1; failing="$failing $s"; '
        "report_only=1 ;;" in body
    )
    assert "REPORT-ONLY failure:" in body


def test_gate_ru_fails_the_gate_step_but_keeps_the_flow_moving() -> None:
    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    gate = next(t for t in template["spec"]["templates"] if t["name"] == "gate")
    body = gate["container"]["args"][0]
    assert "gate:ru|gate:ptp|gate:ptp-deps) exit 1" in body
    assert "exit 0" in body

    gnb_unit = next(
        t for t in template["spec"]["templates"] if t["name"] == "gnb-unit"
    )
    check = next(
        s for group in gnb_unit["steps"] for s in group if s["name"] == "check"
    )
    assert check["continueOn"]["failed"] is True


def test_assert_healthy_remediation_knows_the_gnb_function_list() -> None:
    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert_healthy = next(
        t for t in template["spec"]["templates"] if t["name"] == "assert-healthy"
    )
    env = {e["name"]: e["value"] for e in assert_healthy["container"]["env"]}
    assert env["GNB_FUNCTIONS"] == "{{workflow.parameters.gnbAssertions}}"


def test_the_ru_gate_applies_to_the_monolithic_role_too() -> None:
    body = GATE.read_text(encoding="utf-8")
    assert '[ "$GNB_ROLE" = "du" ] || [ "$GNB_ROLE" = "monolithic" ]' in body


# ---------------------------------------------------------------------------
# N2 is confirmed by the AMF, not only by the kernel (2026-12-07).
#
# `ss`/`/proc/net/sctp/assocs` reported the N2 association as ESTABLISHED for
# hours while the AMF held zero gNBs and refused every reconnect, so both gNB
# gates said `healthy` for a gNB that was not attached to the core at all. The
# witness must stay in lib.sh (shared by both gates) and must never turn an
# unreadable AMF into a failure verdict.
# ---------------------------------------------------------------------------
LIB = REPO / "ops" / "scripts" / "lib.sh"


def test_both_gnb_gates_ask_the_amf_before_trusting_the_sctp_table() -> None:
    for gate in (GATE, REPO / "ops" / "scripts" / "verify-gnb.sh"):
        body = gate.read_text(encoding="utf-8")
        assert "gnb_n2_is_stale" in body, gate.name
    # The verdict it maps to is the actionable one (remediate.sh restarts the
    # Deployment named by GNB_DEPLOY for it).
    assert 'echo "gate:gnb-n2"' in GATE.read_text(encoding="utf-8")


def _amf_call(log_text: str = "", metrics: str = "") -> str:
    """Run one lib.sh AMF helper against a stubbed `kubectl`.

    The stub answers `logs` with $STUB_LOG and `exec ... curl` with $STUB_METRICS,
    so the parsing is exercised exactly as written, without a cluster.
    """
    script = (
        f'. "{LIB}" >/dev/null 2>&1\n'
        "kubectl() {\n"
        '  case "$*" in\n'
        '    *logs*) printf "%s\\n" "$STUB_LOG" ;;\n'
        '    *exec*) printf "%s\\n" "$STUB_METRICS" ;;\n'
        "  esac\n"
        "}\n"
        'amf_n2_verdict 172.21.6.96\n'
    )
    done = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "STUB_LOG": log_text,
            "STUB_METRICS": metrics,
            "GNB_E2_PEER_PORT": "36421",
            "GNB_N2_RECHECK": "0",
        },
    )
    return done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""


def test_a_refusal_after_an_acceptance_is_read_as_refused() -> None:
    log = (
        "12/07 18:27:29.773: [amf] INFO: gNB-N2 accepted[172.21.6.96]:49538 in ng-path module\n"
        "12/07 18:28:03.096: [amf] INFO: gNB-N2[172.21.6.96] connection refused!!!\n"
    )
    assert _amf_call(log_text=log) == "refused"
    # ... and the other order is a healthy attach.
    assert _amf_call(log_text="\n".join(reversed(log.splitlines()))) == "accepted"


def test_another_gnbs_traffic_is_not_mistaken_for_ours() -> None:
    """A second gNB on the same AMF must not decide this gNB's verdict.

    The address is matched with its closing bracket, so `172.21.6.97` (and the
    prefix-sharing `172.21.6.971`) cannot match `172.21.6.96`.
    """
    log = (
        "12/07 18:26:46.552: [amf] INFO: gNB-N2[172.21.6.97] connection refused!!!\n"
        "12/07 18:27:08.593: [amf] INFO: gNB-N2 accepted[172.21.6.971]:47418 in ng-path module\n"
    )
    assert _amf_call(log_text=log) == "absent"


def test_an_empty_window_is_not_a_failure() -> None:
    """A 46-hour-old attach logs nothing in the window: the log must not vote."""
    assert _amf_call(log_text="") == "absent"


def test_an_unreadable_amf_is_never_a_failure() -> None:
    """`unknown`, not `refused`/`0`: a broken measurement must not restart a gNB."""
    script = (
        f'. "{LIB}" >/dev/null 2>&1\n'
        "kubectl() { return 1; }\n"
        'printf "%s|%s|%s\\n" "$(amf_n2_verdict 172.21.6.96)" '
        '"$(amf_gnb_count || echo EMPTY)" "$(gnb_n2_is_stale)"\n'
    )
    done = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "GNB_E2_PEER_PORT": "36421", "GNB_N2_RECHECK": "0"},
    )
    assert done.stdout.strip().splitlines()[-1] == "unknown|EMPTY|unknown"

