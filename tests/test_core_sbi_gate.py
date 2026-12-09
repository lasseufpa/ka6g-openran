"""Can the core's NFs still reach each other?

The pod-level checks cannot answer this. On 2026-12-09 the SMF was recreated and
came back with a new pod IP while the AMF kept dialling the old one for 17 h:
every pod Running, the core gate green, the reconcile loop `Succeeded` — and no
UE could establish a PDU session.

`amf_sbi_stale` / `smf_pfcp_stale` (lib.sh) turn the log into a decision, and
the decision is what decides whether the loop *restarts* an NF. So it is tested
here against a stubbed `kubectl`, with the exact log lines from that incident.

The rule the tests pin: a connect failure is only a FAULT when the address it
names is not the peer's live address today. A startup race names an address that
is alive a moment later, so it must NOT trigger a restart.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "ops" / "scripts" / "lib.sh"
VERIFY_CORE = REPO / "ops" / "scripts" / "verify-core.sh"
REMEDIATE = REPO / "ops" / "scripts" / "remediate.sh"

#: Verbatim from the live AMF (2026-12-09), which is what makes this valuable.
AMF_SBI_FAILURE = (
    "12/09 12:54:28.312: [sbi] WARNING: [7] Failed to connect to 10.233.76.194 "
    "port 7777: No route to host (../lib/sbi/client.c:585)\n"
    "12/09 12:54:28.312: [amf] WARNING: client_cb() failed [-1] "
    "(../src/amf/sbi-path.c:56)\n"
    "12/09 12:54:35.249: [amf] ERROR: [1:0] Cannot receive SBI message "
    "(../src/amf/amf-sm.c:623)\n"
)

SMF_PFCP_FAILURE = (
    "12/05 09:31:02.100: [pfcp] WARNING: Retry to association with peer "
    "[10.233.52.248]:8805 failed (../lib/pfcp/xact.c:123)\n"
)

_KUBECTL_STUB = """#!/bin/sh
case "$*" in
  *"logs deploy/open5gs-amf"*) cat "$AMF_LOG" ;;
  *"logs deploy/open5gs-smf"*) cat "$SMF_LOG" ;;
  *"get pods"*) cat "$PODS" ;;
esac
exit 0
"""


def _ask(helper: str, *, clusters: list[tuple[str, str]], amf_log: str = "",
         smf_log: str = "") -> str:
    """Run a lib.sh decision with a fake kubectl on PATH."""
    tmp = Path(subprocess.run(["mktemp", "-d"], capture_output=True, text=True,
                              check=True).stdout.strip())
    bindir = tmp / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    kubectl.write_text(_KUBECTL_STUB, encoding="utf-8")
    kubectl.chmod(0o755)
    (tmp / "amf.log").write_text(amf_log, encoding="utf-8")
    (tmp / "smf.log").write_text(smf_log, encoding="utf-8")
    # "phase<TAB>deletionTimestamp<TAB>ip<TAB>name" per line, exactly as the
    # `kubectl get pods -o jsonpath` in deploy_pod_ip emits it. An entry whose
    # name starts with "terminating-" is about to be deleted.
    (tmp / "pods").write_text(
        "".join(
            f"{'Terminating' if name.startswith('terminating-') else 'Running'}"
            f"\t{'2026-12-09T13:38:00Z' if name.startswith('terminating-') else ''}"
            f"\t{ip}\t{name}\n"
            for ip, name in clusters
        ),
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "AMF_LOG": str(tmp / "amf.log"),
        "SMF_LOG": str(tmp / "smf.log"),
        "PODS": str(tmp / "pods"),
    }
    out = subprocess.run(
        ["bash", "-c", f'. "{LIB}" >/dev/null 2>&1; {helper}'],
        capture_output=True, text=True, env=env, check=True,
    ).stdout.strip()
    return out


#: The SMF moved: the log names the old address, a pod holds the new one.
MOVED = [
    ("10.233.77.170", "open5gs-smf-57cfdf74bb-4tsdb"),
    ("10.233.77.31", "open5gs-amf-66f6587567-pnp8z"),
]


def test_a_dead_sbi_peer_next_to_a_live_smf_is_stale() -> None:
    """The 2026-12-09 incident: this must be actionable (restart the AMF)."""
    assert _ask("amf_sbi_stale", clusters=MOVED, amf_log=AMF_SBI_FAILURE) == "yes"


def test_a_failure_against_the_live_address_is_not_staleness() -> None:
    """The startup race: the SMF is coming up and its address is already right."""
    clusters = [("10.233.76.194", "open5gs-smf-newpod")]
    assert _ask("amf_sbi_stale", clusters=clusters, amf_log=AMF_SBI_FAILURE) == "no"


def test_no_failure_line_is_not_a_fault() -> None:
    assert _ask("amf_sbi_stale", clusters=MOVED, amf_log="") == "no"
    assert _ask(
        "amf_sbi_stale",
        clusters=MOVED,
        amf_log="12/09 13:00:00.000: [amf] INFO: gNB-N2 accepted[172.21.6.120]\n",
    ) == "no"


def test_a_dead_peer_with_no_smf_at_all_is_not_judged_stale() -> None:
    """The SMF is the broken half, not the pointer — do not restart the AMF."""
    clusters = [("10.233.77.31", "open5gs-amf-66f6587567-pnp8z")]
    assert _ask("amf_sbi_stale", clusters=clusters, amf_log=AMF_SBI_FAILURE) == "unknown"


def test_the_last_failing_address_wins() -> None:
    """A recovered address must not keep the gate red forever."""
    both = (
        "12/09 12:00:00.000: [sbi] WARNING: Failed to connect to 10.233.76.194 "
        "port 7777: No route to host\n"
        "12/09 12:10:00.000: [sbi] WARNING: Failed to connect to 10.233.76.199 "
        "port 7777: No route to host\n"
    )
    clusters = [("10.233.76.199", "open5gs-smf-57cfdf74bb-4tsdb")]
    assert _ask("amf_sbi_stale", clusters=clusters, amf_log=both) == "no"


def test_the_pfcp_leg_is_judged_the_same_way() -> None:
    """SMF -> UPF goes stale the same way, and the UPF is restarted first."""
    moved = [
        ("10.233.76.193", "open5gs-upf-58576c98b6-x4rqt"),
        ("10.233.77.170", "open5gs-smf-57cfdf74bb-4tsdb"),
    ]
    assert _ask("smf_pfcp_stale", clusters=moved, smf_log=SMF_PFCP_FAILURE) == "yes"
    live = [("10.233.52.248", "open5gs-upf-58576c98b6-x4rqt")]
    assert _ask("smf_pfcp_stale", clusters=live, smf_log=SMF_PFCP_FAILURE) == "no"


def test_the_port_decides_which_line_counts() -> None:
    """An SBI failure must not be read as a PFCP one (or the reverse)."""
    assert _ask("smf_pfcp_stale", clusters=MOVED, smf_log=AMF_SBI_FAILURE) == "no"
    assert _ask("amf_sbi_stale", clusters=MOVED, amf_log=SMF_PFCP_FAILURE) == "no"


def test_a_terminating_replica_does_not_mask_the_stale_pointer() -> None:
    """Right after a rollout both pods match the name; the retiring one must lose.

    Its IP is exactly the address the AMF is complaining about, so picking it
    would compare the failure against itself and answer "no" — the detection
    would silently cancel itself for the whole termination window.
    """
    clusters = [
        ("10.233.76.194", "terminating-open5gs-smf-57cfdf74bb-4tsdb"),
        ("10.233.79.229", "open5gs-smf-cb7f7b6bd-6vjjl"),
    ]
    assert _ask("amf_sbi_stale", clusters=clusters, amf_log=AMF_SBI_FAILURE) == "yes"


def test_the_gate_and_the_remediation_stay_wired() -> None:
    """The decision is useless unless the gate asks and the loop can act."""
    gate = VERIFY_CORE.read_text(encoding="utf-8")
    assert "amf_sbi_stale" in gate and '"gate:core-sbi"' in gate
    assert "smf_pfcp_stale" in gate and '"gate:core-pfcp"' in gate

    fix = REMEDIATE.read_text(encoding="utf-8")
    assert "gate:core-sbi)" in fix
    assert "gate:core-pfcp)" in fix
    # Dependency order: UPF -> SMF -> AMF. Each discovers the one before it, so
    # a reordering would leave the same stale pointer behind.
    pfcp = fix[fix.index("gate:core-pfcp)"):]
    pfcp = pfcp[: pfcp.index(";;")]
    assert (
        pfcp.index("CORE_UPF") < pfcp.index("CORE_SMF") < pfcp.index("CORE_AMF")
    )

    sbi = fix[fix.index("gate:core-sbi)"):]
    sbi = sbi[: sbi.index(";;")]
    assert sbi.index("CORE_SMF") < sbi.index("CORE_AMF")
