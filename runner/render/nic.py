"""Host-side NIC preparation for a commercial radio unit, applied by a DaemonSet.

An OCUDU gNB on an Open Fronthaul radio needs two things from the host NIC that
a ``SriovNetworkNodePolicy`` cannot express:

* **PF ring buffers** (``ethtool -G``) — the operator has no field for them;
* **a per-VF MAC, and the VLAN the fronthaul is tagged with** — ``SriovNetwork``
  can tag a network, but a MAC per VF has no equivalent, and the tag has to be
  on the VF *before* the gNB binds it to DPDK.

Today both are applied by hand, per machine, as systemd units — so a new gNB
node is a manual step and a re-installed node silently loses them.  This module
turns that into one DaemonSet per **(node, PF)** pair, rendered from
``nodes[].nics[]`` and applied by the ``nic`` deploy step:

* it **waits** for the PF and its VFs, because the operator creates them
  asynchronously and they are absent when the pod starts;
* it **compares before writing**, so a restart on an already-correct node
  touches nothing (re-running ``ip link set ... vf`` on a live, DPDK-bound VF is
  not something to do on a schedule);
* it **re-checks** every ``VERIFY_INTERVAL`` and re-applies on drift, because the
  operator rewrites VF attributes whenever its policy is re-applied and a driver
  reload drops the ring sizes.

Per PF, not per node: a machine with two commercial radios may carry each on its
own NIC, and the two then need different ring sizes and different VFs.  One
DaemonSet per pair keeps each script to a single ``PF=`` constant, which is what
makes the rendered script readable with ``kubectl get cm -o yaml``.

Readiness is a marker file, not "the process started", so
``kubectl rollout status`` — and therefore the deploy step — fails when the NIC
never reached the requested state.  That is the difference from the systemd
units: failure is reported where the deployment can see it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Iterator

from ..addressing import AddressPlan
from ..config import NicTuning, VfSettings

#: The tooling image (also used by the ops step pods).  It must carry bash,
#: ``iproute2`` and ``ethtool``; ``ops/image/Dockerfile`` installs all three.
NIC_IMAGE_REPO = "ka6g-ops"
NIC_IMAGE_TAG = "0.1.1"

MARKER = "/var/run/nic-ready"

#: ConfigMap key AND the path the container runs.  One constant: these two
#: drifting apart is a CrashLoopBackOff with a "No such file" that looks like a
#: missing ConfigMap mount.
SCRIPT_NAME = "nic-prep.sh"

#: Kubernetes object names and label values share the 63-character DNS label
#: limit, and ``nic-prep-<node>-<pf>`` can get close; past it, a hash keeps two
#: long PFs distinct instead of truncating them into one collision.
MAX_NAME = 63


def slug(pf: str) -> str:
    """A PF name as a DNS-1123 label fragment (``enp23s0f1np1``, ``eth0``)."""
    return "".join(c if c.isalnum() else "-" for c in pf.lower()).strip("-")


def _name(node: str, pf: str) -> str:
    """``nic-prep-<node>-<pf>``: object name, label value and rollout target."""
    name = f"nic-prep-{node}-{slug(pf)}"
    if len(name) <= MAX_NAME:
        return name
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    return f"{name[: MAX_NAME - 9]}-{digest}"


@dataclass(frozen=True)
class NicTarget:
    """One (node, PF) pair that needs host-side preparation.

    Exists so the renderer and the deploy step cannot disagree: both walk
    :func:`targets`, so the object name in ``rollout status`` is the one that was
    written to disk.
    """

    node: str
    pf: str
    nic: NicTuning
    namespace: str

    @property
    def name(self) -> str:
        return _name(self.node, self.pf)

    @property
    def artifact(self) -> str:
        return f"nic/{self.node}/{slug(self.pf)}/manifest.yaml"


def targets(plan: AddressPlan) -> Iterator[NicTarget]:
    """Every declared NIC block, with the namespace it belongs in.

    The DaemonSet is placed next to the radio it prepares: the namespace of a
    gNB on that node using this PF, or failing that of any gNB on the node.
    """
    for node_name, node in plan.testbed.nodes.items():
        gnbs = [g for g in plan.testbed.gnbs if g.node == node_name]
        if not gnbs:  # pragma: no cover - config validation warns, not errors
            continue
        for pf, nic in node.nics.items():
            if nic.ring_rx is None and nic.ring_tx is None and not nic.vfs:
                # A block may declare only a PTP role: nothing to prepare here,
                # and a DaemonSet that writes nothing is just another pod to
                # keep alive.  The PTP step owns that interface.
                continue
            # The namespace of the radio this NIC serves.  A simulated gNB has
            # no NIC at all, so it must never be chosen as the owner: the
            # DaemonSet would land in the simulator's namespace.
            radios = [g for g in gnbs if not g.simulated]
            owner = next(
                (g for g in radios if g.radio.pf == pf),
                radios[0] if radios else gnbs[0],
            )
            yield NicTarget(
                node=node_name, pf=pf, nic=nic, namespace=owner.namespace
            )


def _on_off(value: bool) -> str:
    return "on" if value else "off"


def script(plan: AddressPlan, target: NicTarget) -> str:
    """The converge script for one (node, PF), with the values baked in.

    Generated rather than parameterised through env vars: the ConfigMap is
    rendered anyway, and a literal ``ip link set`` line is far easier to audit
    with ``kubectl get cm -o yaml`` than a spec string parsed by sh.
    """
    nic = target.nic
    assert nic is not None

    checks: list[str] = []
    applies: list[str] = []
    for vf in nic.vfs:
        checks.append(
            "check_vf {index} {mac} {vlan} {spoof} {trust}".format(
                index=vf.index,
                mac=f"'{vf.mac}'" if vf.mac else "''",
                vlan=f"'{vf.vlan}'" if vf.vlan is not None else "''",
                spoof=f"'{_on_off(vf.spoofchk)}'" if vf.spoofchk is not None else "''",
                trust=f"'{_on_off(vf.trust)}'" if vf.trust is not None else "''",
            )
        )
        applies.extend(_vf_commands(target.pf, vf))

    body = "\n".join(f"    {line}" for line in applies) or "    : # nothing to apply"
    checks_block = "\n".join(f"    {line} || drift=1" for line in checks) or "    :"

    ring_check = ""
    if nic.ring_rx is not None or nic.ring_tx is not None:
        ring_check = (
            "    check_ring "
            f"'{nic.ring_rx if nic.ring_rx is not None else ''}' "
            f"'{nic.ring_tx if nic.ring_tx is not None else ''}' || drift=1"
        )

    ring_apply = ""
    if nic.ring_rx is not None or nic.ring_tx is not None:
        args = []
        if nic.ring_rx is not None:
            args.append(f"rx {nic.ring_rx}")
        if nic.ring_tx is not None:
            args.append(f"tx {nic.ring_tx}")
        ring_apply = f"    ethtool -G \"$PF\" {' '.join(args)} 2>&1 | sed 's/^/    ethtool: /'"

    vf_indices = " ".join(str(vf.index) for vf in nic.vfs)

    return f"""#!/bin/bash
# Host NIC preparation for an Open Fronthaul radio unit.
#
# GENERATED by `python -m runner render` from testbed.yaml — do not edit here.
#
# The SR-IOV operator creates the VFs, but it cannot set a per-VF MAC, the
# fronthaul VLAN, or the PF ring buffers.  This script converges exactly those,
# and only those:
#
#   * wait (bounded) for the PF and its VFs — the operator creates them
#     asynchronously and they do not exist when this pod starts;
#   * compare, and write only on a difference, so restarting on a node that is
#     already correct touches nothing;
#   * re-check every $INTERVAL and re-apply on drift: the operator rewrites VF
#     attributes when its policy is re-applied, and a driver reload drops the
#     ring sizes.
#
# Anything this build of iproute2/ethtool cannot report is treated as "unknown"
# and skipped rather than as drift; otherwise a cosmetic output change would
# turn into a rewrite loop on a live VF.
set -uo pipefail

PF='{target.pf}'
INTERVAL="${{VERIFY_INTERVAL:-30}}"
WAIT="${{WAIT_TIMEOUT:-180}}"
MARKER='{MARKER}'

log() {{ printf '%s %s\\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }}

vf_line() {{ ip link show dev "$PF" 2>/dev/null | grep -E "^[[:space:]]*vf $1[[:space:]]" | head -n1; }}

# check_vf <index> <mac|''> <vlan|''> <spoofchk on|off|''> <trust on|off|''>
check_vf() {{
    local index="$1" mac="$2" vlan="$3" spoof="$4" trust="$5" line
    line=$(vf_line "$index")
    if [ -z "$line" ]; then
        log "vf $index is absent"
        return 1
    fi
    if [ -n "$mac" ] && ! printf '%s' "$line" | grep -qi "link/ether $mac"; then
        log "vf $index mac is not $mac"
        return 1
    fi
    if [ -n "$vlan" ]; then
        if [ "$vlan" = "0" ]; then
            # Untagged: any 'vlan N' on the line would double-tag the fronthaul.
            if printf '%s' "$line" | grep -qE ' vlan [0-9]+'; then
                log "vf $index carries a VLAN the file does not ask for"
                return 1
            fi
        elif ! printf '%s' "$line" | grep -qE " vlan $vlan[, ]"; then
            log "vf $index vlan is not $vlan"
            return 1
        fi
    fi
    if [ -n "$spoof" ] && ! printf '%s' "$line" | grep -q "spoof checking $spoof"; then
        log "vf $index spoof checking is not $spoof"
        return 1
    fi
    if [ -n "$trust" ] && ! printf '%s' "$line" | grep -q "trust $trust"; then
        log "vf $index trust is not $trust"
        return 1
    fi
    return 0
}}

# check_ring <rx|''> <tx|''>
check_ring() {{
    local want_rx="$1" want_tx="$2" out got_rx got_tx
    out=$(ethtool -g "$PF" 2>/dev/null) || {{ log "ethtool -g $PF unreadable"; return 0; }}
    got_rx=$(printf '%s\\n' "$out" | awk '/Current hardware settings:/{{cur=1;next}} cur&&$1=="RX:"{{print $2;exit}}')
    got_tx=$(printf '%s\\n' "$out" | awk '/Current hardware settings:/{{cur=1;next}} cur&&$1=="TX:"{{print $2;exit}}')
    if [ -n "$want_rx" ] && [ -n "$got_rx" ] && [ "$got_rx" != "$want_rx" ]; then
        log "ring rx is $got_rx, want $want_rx"
        return 1
    fi
    if [ -n "$want_tx" ] && [ -n "$got_tx" ] && [ "$got_tx" != "$want_tx" ]; then
        log "ring tx is $got_tx, want $want_tx"
        return 1
    fi
    return 0
}}

state_ok() {{
    local drift=0
{ring_check}
{checks_block}
    return "$drift"
}}

apply_state() {{
{ring_apply}
{body}
}}

wait_ready() {{
    local deadline=$(( $(date +%s) + WAIT ))
    while ! ip link show dev "$PF" >/dev/null 2>&1; do
        if [ "$(date +%s)" -ge "$deadline" ]; then
            log "PF $PF did not appear within ${{WAIT}}s"
            return 1
        fi
        log "waiting for PF $PF"
        sleep 2
    done
    for vf in {vf_indices or "''"}; do
        [ -n "$vf" ] || continue
        while [ -z "$(vf_line "$vf")" ]; do
            if [ "$(date +%s)" -ge "$deadline" ]; then
                log "vf $vf did not appear within ${{WAIT}}s (is the SR-IOV policy applied?)"
                return 1
            fi
            log "waiting for vf $vf on $PF"
            sleep 2
        done
    done
    return 0
}}

ensure() {{
    if state_ok; then
        log "NIC already in the requested state"
        return 0
    fi
    log "applying the requested NIC state"
    apply_state
    sleep 1
    if state_ok; then
        log "NIC is now in the requested state"
        return 0
    fi
    log "state still differs after applying (see above)"
    return 1
}}

if ! wait_ready; then
    exit 1
fi

# The marker is the readiness probe's only input, so it is written ONLY when the
# NIC is verifiably in the requested state.  Writing it unconditionally would
# turn "the pod started" into "the pod is fine" -- the exact failure mode the
# systemd units had.
if ensure; then
    touch "$MARKER"
    log "ready marker written to $MARKER; checking every ${{INTERVAL}}s"
else
    log "not marking ready: the NIC is not in the requested state"
fi

while true; do
    sleep "$INTERVAL" &
    wait $!
    if ! state_ok; then
        log "drift detected, re-applying"
        if ensure; then
            touch "$MARKER"
        fi
    fi
done
"""


def _vf_commands(pf: str, vf: VfSettings) -> list[str]:
    """The two ``ip link set`` calls this VF needs.

    Two calls rather than one: the recipe this replaces (``set-vf-mac.service``)
    writes the link attributes and ``trust`` separately, and there is no reason
    to gamble on a combined message against a live DPDK-bound VF.
    """
    attributes: list[str] = []
    if vf.mac:
        attributes += ["mac", vf.mac]
    if vf.vlan is not None:
        attributes += ["vlan", str(vf.vlan)]
    if vf.spoofchk is not None:
        attributes += ["spoofchk", _on_off(vf.spoofchk)]
    if vf.mtu is not None:
        attributes += ["mtu", str(vf.mtu)]

    lines: list[str] = []
    if attributes:
        lines.append(f'ip link set dev "{pf}" vf {vf.index} {" ".join(attributes)}')
    if vf.trust is not None:
        lines.append(f'ip link set dev "{pf}" vf {vf.index} trust {_on_off(vf.trust)}')
    return lines


def render(plan: AddressPlan, target: NicTarget) -> list[dict[str, Any]]:
    """The ConfigMap (script) and DaemonSet (pod) for one (node, PF)."""
    namespace = target.namespace
    name = target.name
    labels = {
        "app": "nic-prep",
        "ka6g-testbed/node": target.node,
        "ka6g-testbed/pf": slug(target.pf),
    }

    configmap = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels)},
        "data": {SCRIPT_NAME: script(plan, target)},
    }

    daemonset = {
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {**labels, "app.kubernetes.io/part-of": "ka6g-testbed"},
        },
        "spec": {
            "selector": {"matchLabels": dict(labels)},
            "updateStrategy": {
                "type": "RollingUpdate",
                "rollingUpdate": {"maxUnavailable": 1},
            },
            "template": {
                "metadata": {"labels": dict(labels)},
                "spec": {
                    # One pod, on the node it prepares.  A DaemonSet (not a Job)
                    # so a reboot or a node re-image re-runs it by itself.
                    "nodeSelector": {"kubernetes.io/hostname": target.node},
                    # hostNetwork is what makes the host's PF visible to `ip`
                    # and `ethtool`; privileged is what allows writing to it.
                    # Nothing host-PID, nothing mounted from the host: if this
                    # needed the host filesystem it would be the systemd route.
                    "hostNetwork": True,
                    "dnsPolicy": "ClusterFirstWithHostNet",
                    "terminationGracePeriodSeconds": 5,
                    "containers": [
                        {
                            "name": "nic-prep",
                            "image": (
                                f"{plan.testbed.cluster.registry}/"
                                f"{NIC_IMAGE_REPO}:{NIC_IMAGE_TAG}"
                            ),
                            # The image tag is mutable in this repo; a stale
                            # cached copy without ethtool would fail on the node.
                            "imagePullPolicy": "Always",
                            "command": ["/bin/bash", f"/scripts/{SCRIPT_NAME}"],
                            "env": [
                                {"name": "VERIFY_INTERVAL", "value": "30"},
                                {"name": "WAIT_TIMEOUT", "value": "180"},
                            ],
                            "securityContext": {"privileged": True},
                            # The marker is the evidence: readiness means the
                            # NIC reached the requested state, not that the
                            # process started.
                            "readinessProbe": {
                                "exec": {
                                    "command": ["/bin/bash", "-c", f"test -f {MARKER}"]
                                },
                                "initialDelaySeconds": 5,
                                "periodSeconds": 10,
                                "failureThreshold": 3,
                            },
                            "resources": {
                                "requests": {"cpu": "10m", "memory": "16Mi"},
                                "limits": {"cpu": "200m", "memory": "64Mi"},
                            },
                            "volumeMounts": [
                                {"name": "script", "mountPath": "/scripts", "readOnly": True}
                            ],
                        }
                    ],
                    "volumes": [
                        {"name": "script", "configMap": {"name": name}}
                    ],
                },
            },
        },
    }
    return [configmap, daemonset]
