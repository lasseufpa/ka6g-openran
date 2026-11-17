#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
RIC_DEP_DIR="$SCRIPT_DIR/ric-dep"

POLICY_NAMESPACE="${POLICY_NAMESPACE:-ricplt}"
POLICY_CONFIGMAP="ka6g-a1-policy-types"
POLICY_JOB="ka6g-a1-policy-types"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

command -v kubectl >/dev/null 2>&1 || die "kubectl is required"
[[ -x "$RIC_DEP_DIR/bin/uninstall" ]] || die "official uninstaller not found: $RIC_DEP_DIR/bin/uninstall"

printf '=== removing project-owned A1 policy installer resources ===\n'
kubectl -n "$POLICY_NAMESPACE" delete job "$POLICY_JOB" --ignore-not-found
kubectl -n "$POLICY_NAMESPACE" delete configmap "$POLICY_CONFIGMAP" --ignore-not-found

printf '=== uninstalling the official Near-RT-RIC ===\n'
"$RIC_DEP_DIR/bin/uninstall"

printf 'Near-RT-RIC uninstall completed\n'