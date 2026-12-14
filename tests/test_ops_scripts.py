"""The ops shell scripts, tested where a decision can be isolated.

The gates are bash because that is what exists in a step pod, but one of their
decisions is pure — "is this xApp too young for its health to be judged?" — and
it is the one that decides whether an acting loop *restarts* a component. It
lives in `lib.sh` as `xapp_too_young` precisely so it can be exercised here,
without a cluster and without a clock.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "ops" / "scripts" / "lib.sh"


def _too_young(started: str, min_age: str) -> bool:
    """Ask the shell helper, exactly as verify-xapp.sh does."""
    script = f'. "{LIB}"\nif xapp_too_young "{started}" "{min_age}"; then echo yes; else echo no; fi'
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    ).stdout.strip()
    return out == "yes"


def _ago(seconds: int) -> str:
    return subprocess.run(
        ["date", "-u", "-d", f"-{seconds} seconds", "+%Y-%m-%dT%H:%M:%SZ"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_a_young_xapp_is_not_judged() -> None:
    """The whole point: a pod that cannot have flushed yet is not blamed."""
    assert _too_young(_ago(5), "180s")
    assert _too_young(_ago(60), "180s")
    assert _too_young(_ago(179), "180s")


def test_a_mature_xapp_is_judged() -> None:
    assert not _too_young(_ago(180), "180s")
    assert not _too_young(_ago(600), "180s")


def test_zero_disables_the_guard() -> None:
    """Escape hatch: judge immediately, as the gate did before this existed."""
    assert not _too_young(_ago(1), "0")


def test_an_unreadable_age_never_masks_a_fault() -> None:
    """A broken clock must fail towards judging, not towards silence.

    An empty or unparseable `startTime` parses to epoch 0, i.e. "ancient", so the
    health check runs and a genuinely broken xApp is still reported.
    """
    assert not _too_young("", "180s")
    assert not _too_young("not-a-timestamp", "180s")


def test_a_timestamp_in_the_future_is_not_young() -> None:
    """Clock skew between node and shell must not silence the gate either."""
    future = subprocess.run(
        ["date", "-u", "-d", "+1 hour", "+%Y-%m-%dT%H:%M:%SZ"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert not _too_young(future, "180s")


def _ru_ofh_result(
    log_text: str,
    *,
    threshold: int = 20,
    window: int = 8000,
) -> tuple[int, bool]:
    script = (
        f'. "{LIB}" >/dev/null 2>&1\n'
        'GNB_LOG_CACHE="$STUB_LOG"\n'
        'if gnb_ru_ofh_fault; then fault=yes; else fault=no; fi\n'
        'printf "%s|%s\\n" "$(gnb_ru_ofh_miss_count)" "$fault"\n'
    )
    done = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/bin:/bin",
            "STUB_LOG": log_text,
            "GNB_RU_OFH_MISS_THRESHOLD": str(threshold),
            "GNB_RU_OFH_MISS_WINDOW": str(window),
        },
    )
    count, fault = done.stdout.strip().split("|")
    return int(count), fault == "yes"


def _ofh_miss(kind: str = "uplink") -> str:
    return (
        "2026-12-14T16:46:11.189365 [OFH     ] [W] Sector#0: "
        f"missed incoming User-Plane {kind} messages for slot '390.18', symbol '0'"
    )


def test_repeated_ofh_missing_uplink_messages_are_an_ru_fault() -> None:
    """The live 2026-12-14 failure: PRACH/RAR ok, Msg3 uplink User-Plane absent."""
    log = "\n".join([_ofh_miss() for _ in range(19)] + [_ofh_miss("PRACH")])
    assert _ru_ofh_result(log, threshold=20) == (20, True)
    assert _ru_ofh_result(log.rsplit("\n", 1)[0], threshold=20) == (19, False)


def test_unrelated_ofh_warnings_are_not_an_ru_fault() -> None:
    log = "\n".join([
        "2026-12-14T16:46:11.189365 [OFH     ] [W] Sector#0: dropped late downlink resource grid in slot '390.18'",
        "2026-12-14T16:46:11.189365 [OFH     ] [W] Sector#0: dropped late PRACH request in slot '390.18'",
        "2026-12-14T16:46:11.189365 [PHY     ] [I] cell scheduling active",
    ])
    assert _ru_ofh_result(log) == (0, False)


def test_ru_detection_only_counts_the_recent_tail() -> None:
    old = "\n".join(_ofh_miss() for _ in range(25))
    recent = "\n".join(f"2026-12-14T16:46:11.189365 [PHY     ] [I] line {i}" for i in range(15))
    log = old + "\n" + recent
    assert _ru_ofh_result(log, threshold=5, window=10) == (0, False)
    assert _ru_ofh_result(log, threshold=5, window=100) == (25, True)


def test_the_ru_verdict_is_wired_into_both_gnb_gates() -> None:
    for name in ("verify-gnb-function.sh", "verify-gnb.sh"):
        body = (REPO / "ops" / "scripts" / name).read_text(encoding="utf-8")
        assert "gnb_ru_ofh_fault" in body
        assert "gnb_ru_ofh_report" in body
        assert 'echo "$V_GATE_RU"' in body


def test_the_ru_report_blames_local_ptp_before_the_oru() -> None:
    """gate:ru was caused by a local linuxptp sync failure (2026-12-14).

    The OFH-miss diagnosis must send the operator to the node's linuxptp pod
    first, because an unlocked host clock makes a healthy O-RU lose sync and
    produces exactly this DU log signature.
    """
    lib = LIB.read_text(encoding="utf-8")
    report = lib[lib.index("gnb_ru_ofh_report()") :]
    assert "linuxptp synchroniser FIRST" in report
    assert "./verify-ptp.sh" in report
    assert 'V_GATE_PTP="gate:ptp"' in lib
    assert 'V_GATE_PTP_DEPS="gate:ptp-deps"' in lib


def test_the_gate_still_consults_the_helper() -> None:
    """The decision must stay wired into the gate, not just exist in lib.sh."""
    gate = (REPO / "ops" / "scripts" / "verify-xapp.sh").read_text(encoding="utf-8")
    assert 'xapp_too_young "$started" "$XAPP_HEALTH_MIN_AGE"' in gate
    # ... and it must answer a verdict that no remediation acts on.
    assert 'echo "$V_SKIPPED"' in gate


CCC = REPO / "ops" / "scripts" / "verify-ccc-xapp.sh"


def test_the_ccc_ack_witness_points_at_the_controlled_function() -> None:
    """The ACK witness must read the log of the function that owns the node.

    On a split gNB the monolithic release does not exist, so the default
    ($GNB_DEPLOY=ocudu-gnb) found no pod, the witness was unreadable, and the
    gate reported gate:ccc-ack although the RAN had acknowledged — which cost
    every split pass a second full assertion attempt (measured 2026-12-01).
    """
    body = CCC.read_text(encoding="utf-8")
    # The mapping is driven by the node prefix the xApp controls.
    assert "gnbd_*)" in body and "ocudu-du" in body
    assert "gnbc_*)" in body and "ocudu-cu-up" in body
    assert "gnb_*)" in body and "ocudu-cu-cp" in body
    # A monolithic release matches none of those names, so the defaults survive.
    assert "[ -n \"$deploy\" ] || return 0" in body
    # ... and it must actually be called before the witness reads the log.
    witness = body.index("ccc_witness_point_at_target\n        if gnb_ack=")
    assert witness > 0
    assert "GNB_LOG_FILE=\"$log\"" in body


# --------------------------------------------------------------------------- #
# which gNB does a gate look at
# --------------------------------------------------------------------------- #


def _resolve(gnb_function: str) -> dict[str, str]:
    """Source lib.sh and report what it resolved GNB_FUNCTION into."""
    script = (
        f'GNB_FUNCTION="{gnb_function}"\n'
        f'. "{LIB}"\n'
        'echo "$GNB_DEPLOY|$GNB_ROLE|$GNB_CONTAINER_NAME|$GNB_LOG_FILE"'
    )
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    ).stdout.strip()
    deploy, role, container, log = out.split("|")
    return {
        "deploy": deploy,
        "role": role,
        "container": container,
        "log": log,
    }


def test_a_gate_follows_the_function_it_was_given() -> None:
    """A split is three Deployments; the gate has to look at the right one.

    `verify-mininet.sh` reported "the gNB pod is not Running" and skipped, and
    `verify-ric.sh` lost its corroboration, on a healthy split — both were
    probing the monolithic release name because the role mapping lived in
    verify-gnb-function.sh only (2026-12-12).
    """
    assert _resolve("gnb1-cu-cp:cu_cp") == {
        "deploy": "gnb1-cu-cp",
        "role": "cu_cp",
        "container": "ocudu-cu-cp",
        "log": "/var/log/ocudu/cu_cp.log",
    }
    assert _resolve("gnb1-cu-up:cu_up")["container"] == "ocudu-cu-up"
    # The DU starts a new log directory per start, so the path is a sentinel.
    du = _resolve("gnb1-du:du")
    assert du["container"] == "ocudu-du"
    assert du["log"] == "auto"


def test_without_a_function_every_gate_keeps_the_monolithic_default() -> None:
    assert _resolve("") == {
        "deploy": "ocudu-gnb",
        "role": "monolithic",
        "container": "ocudu-gnb",
        "log": "/var/log/ocudu/gnb.log",
    }


def test_an_unknown_role_is_refused_rather_than_guessed() -> None:
    result = subprocess.run(
        ["bash", "-c", f'GNB_FUNCTION="gnb1:cu" \n. "{LIB}"'],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "unknown role" in result.stderr
