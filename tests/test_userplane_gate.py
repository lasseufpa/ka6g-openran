"""The user-plane gate, tested where its decisions are pure and where they are
easy to get silently wrong.

`verify-userplane.sh` RUNS a packet test, so it cannot be exercised without a
testbed. But three of its decisions are pure — "did the probe really use the
PDU session?", "did it succeed?", "which address did it use?" — and they are
exactly the decisions that turn a broken measurement into a green gate. They
live as `userplane_*` helpers so they can be checked here, with no cluster.

The rest of the file pins the traps that were paid for in this repo:

  * `SO_BINDTODEVICE` — without it the probe follows the pod's default route on
    eth0 and silently measures the CNI instead of the gNB;
  * `ovs-ofctl -O OpenFlow13` — the switches are OF1.3, the default fails;
  * `kubectl logs deploy/<name>` (not `exec deploy/<name>`) — exec treats the
    argument as a POD name;
  * `sh -c 'command -v python3'` — `command` is a shell builtin, so
    `kubectl exec -- command ...` fails with "exec: command: not found";
  * bounded log reads — the CU-UP log grows forever;
  * the gate never mutates the cluster.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GATE = REPO / "ops" / "scripts" / "verify-userplane.sh"
BODY = GATE.read_text(encoding="utf-8")


def _eval(expr: str, **env: str) -> str:
    """Source the gate (which also loads lib.sh) and evaluate `expr`."""
    script = f'. "{GATE}"\n{expr}'
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True, text=True, check=True,
        env={**os.environ, **env},
    ).stdout.strip()


# --- pure decisions ---------------------------------------------------------

def test_an_address_in_the_pdu_pool_is_accepted() -> None:
    assert _eval('userplane_in_pool 10.45.0.2 && echo yes || echo no') == "yes"
    assert _eval('userplane_in_pool 10.45.255.254 && echo yes || echo no') == "yes"


def test_the_pod_eth0_address_is_not_accepted() -> None:
    """The exact failure this guard exists for: a probe that escaped the TUN."""
    assert _eval('userplane_in_pool 10.233.64.238 && echo yes || echo no') == "no"


def test_the_pool_prefix_is_configurable() -> None:
    assert _eval(
        'userplane_in_pool 10.46.0.5 && echo yes || echo no',
        USERPLANE_UE_POOL_PREFIX="10.46.",
    ) == "yes"


def test_probe_success_requires_a_whole_ok_field() -> None:
    assert _eval('userplane_probe_ok "RESULT ok=1 mode=icmp src=10.45.0.2" && echo yes || echo no') == "yes"
    assert _eval('userplane_probe_ok "RESULT ok=0 src=10.45.0.2 errors=tcp:refused" && echo yes || echo no') == "no"
    # `ok=10` must not satisfy `ok=1`.
    assert _eval('userplane_probe_ok "RESULT ok=10 src=10.45.0.2" && echo yes || echo no') == "no"


def test_probe_fields_are_extracted() -> None:
    line = "RESULT ok=1 mode=icmp src=10.45.0.2 got=5/5 rtt_ms=62.9"
    assert _eval(f'userplane_probe_field "{line}" src') == "10.45.0.2"
    assert _eval(f'userplane_probe_field "{line}" mode') == "icmp"
    assert _eval(f'userplane_probe_field "{line}" absent') == ""


# --- the probe itself -------------------------------------------------------

def test_the_probe_binds_to_the_pdu_device() -> None:
    """A source address outside the pool means the kernel used eth0."""
    assert "SO_BINDTODEVICE = 25" in BODY
    assert "sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE" in BODY
    assert "--dev" in BODY


def test_the_probe_can_fall_back_to_tcp() -> None:
    """ICMP needs CAP_NET_RAW; a TCP handshake proves the same round trip."""
    assert 'ap.add_argument("--mode", choices=("auto", "icmp", "tcp")' in BODY
    assert "def tcp_once(" in BODY


# --- traps that produced false results --------------------------------------

def test_switch_counters_use_openflow_13() -> None:
    assert "ovs-ofctl -O OpenFlow13 dump-ports" in BODY


def test_the_smf_log_is_read_with_logs_not_exec() -> None:
    assert 'logs "deploy/open5gs-smf"' in BODY
    assert 'exec "deploy/open5gs-smf"' not in BODY


def test_python3_is_probed_through_a_shell() -> None:
    assert "sh -c 'command -v python3" in BODY


def test_no_request_timeout_is_used() -> None:
    """Any non-zero --request-timeout loses the in-cluster config (2026-09-21)."""
    assert "--request-timeout" not in BODY


def test_the_cuup_log_read_is_bounded() -> None:
    """The CU-UP log grows without bound; a whole-file read hangs the gate."""
    assert "tail -n 50000 /var/log/ocudu/cu_up.log" in BODY
    assert "wc -l" not in BODY


# --- contract and blast radius ---------------------------------------------

def test_the_gate_never_mutates_the_cluster() -> None:
    for verb in ("apply", "patch", "delete", "annotate", "label", "scale", "rollout"):
        for line in BODY.splitlines():
            if line.lstrip().startswith("#"):
                continue          # comments may name the verb
            if "kubectl" in line:
                assert f" {verb} " not in f" {line} ", f"mutation in: {line}"


def test_it_is_sourceable_and_runs_only_when_executed() -> None:
    assert 'if [ "${BASH_SOURCE[0]}" = "$0" ]; then' in BODY
    assert "userplane_gate | { read -r v; verdict \"$v\"; }" in BODY
    # ... and the function really is defined after sourcing.
    assert _eval('type -t userplane_gate') == "function"


def test_each_layer_has_its_own_verdict() -> None:
    for token in (
        "gate:userplane-deps",
        "gate:userplane-wiring",
        "gate:userplane-n3",
        "gate:userplane-pdu",
        "gate:userplane-egress",
        "gate:userplane-transport",
        "gate:userplane-downlink",
        "gate:userplane-ran",
        "gate:userplane-core",
    ):
        assert token in BODY


def test_the_layers_are_judged_in_order() -> None:
    """The verdict must name the FIRST broken layer, not an arbitrary one."""
    order = [
        '"$V_GATE_USERPLANE_DEPS"',
        '"$V_GATE_USERPLANE_WIRING"',
        '"$V_GATE_USERPLANE_N3"',
        '"$V_GATE_USERPLANE_PDU"',
        '"$V_GATE_USERPLANE_CORE"',
        '"$V_GATE_USERPLANE_RAN"',
        '"$V_GATE_USERPLANE_EGRESS"',
        '"$V_GATE_USERPLANE_TRANSPORT"',
        '"$V_GATE_USERPLANE_DOWNLINK"',
    ]
    positions = [BODY.index(text) for text in order]
    assert positions == sorted(positions)


def test_every_simulated_gnb_is_probed() -> None:
    """Each `count:` member has its own gNB process; one working member is not enough."""
    assert "rows=$(_sim_fleets)" in BODY
    assert "_sim_first_fleet" not in BODY
    assert 'done <<< "$rows"' in BODY
    assert "while IFS= read -r pod; do" in BODY


def test_the_upf_nat_counter_is_the_core_witness() -> None:
    """A UE packet that left through the core must move POSTROUTING MASQUERADE."""
    assert "_nat_bytes()" in BODY
    assert "iptables -t nat -L POSTROUTING -v -n" in BODY
    assert "UPF NAT (POSTROUTING MASQUERADE)" in BODY


def test_the_no_fabric_control_runs_before_the_fabric_probe() -> None:
    """A control measured after the failure return could never be read."""
    control = BODY.index("control (${cns}, no fabric)")
    loop = BODY.index("while IFS=$'\\t' read -r ue_ns ue_rel ue_id ues; do")
    assert control < loop
    assert "control (no fabric) PASSED -> the transport is at fault" in BODY
    assert "control (no fabric) ALSO FAILED -> core-wide" in BODY


def test_the_split_leg_is_judged_on_the_ue_own_traffic() -> None:
    """An inbound ping is not a fair probe: some boards drop ICMP.

    The live UE (2026-12-02) passed traffic normally but never answered an
    inbound echo, so the first version reported gate:userplane-downlink.
    """
    assert "USERPLANE_TRAFFIC_WINDOW" in BODY
    branch = BODY[BODY.index("live PDU session(s) on"):]
    assert 'sleep "$USERPLANE_TRAFFIC_WINDOW"' in branch
    assert "_nat_bytes" in branch
    assert "the UE's uplink was NATed" in branch


def test_the_cu_up_live_session_uses_the_e1_identity() -> None:
    """The E1 log says `cu_cp_ue=N`; a bare `ue=N` match finds no session at all.

    The first version matched `ue=` and reported "no live PDU session" while the
    UE was passing traffic (live, 2026-12-02), which hid the whole split leg.
    """
    body = BODY[BODY.index("_cuup_live_ues()"):]
    body = body[:body.index("_recent_ue_ips")]
    assert "/^cu_cp_ue=[0-9]+$/" in body
    assert "/^ue=[0-9]+$/" not in body


def test_wiring_alone_is_not_healthy() -> None:
    """A reachable N3 leg is a wiring fact; only a measured packet is a pass."""
    assert "local measured=0" in BODY
    assert 'if [ "$measured" != "1" ]; then' in BODY
    assert BODY.index("measured=1") < BODY.index('if [ "$measured" != "1" ]')


def test_a_radio_blocker_is_skipped_not_blamed_on_the_user_plane() -> None:
    """No live session on the split gNB is a radio/RRC fact, not a data fault."""
    assert "no live PDU session on" in BODY
    # The branch must end with the non-actionable token, never with a gate.
    branch = BODY[BODY.index("no live PDU session on"):]
    assert '_up_end "$V_SKIPPED"' in branch[:branch.index("live PDU session(s)")]
    assert "RRC outcome" in BODY
