#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
RIC_DEP_DIR="$SCRIPT_DIR/ric-dep"
POLICY_DIR="$SCRIPT_DIR/policies"
POLICY_MANIFEST="$SCRIPT_DIR/policy-installer/job.yaml"

OVERRIDE_FILE="${OVERRIDE_FILE:-$SCRIPT_DIR/overrides/example_recipe_oran_m_release.yaml}"
POLICY_CONFIGMAP="ka6g-a1-policy-types"
POLICY_JOB="ka6g-a1-policy-types"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

command -v helm >/dev/null 2>&1 || die "helm is required"
command -v kubectl >/dev/null 2>&1 || die "kubectl is required"
[[ -x "$RIC_DEP_DIR/bin/install" ]] || die "official installer not found: $RIC_DEP_DIR/bin/install"
[[ -f "$OVERRIDE_FILE" ]] || die "override file not found: $OVERRIDE_FILE"
[[ -d "$POLICY_DIR" ]] || die "policy directory not found: $POLICY_DIR"
[[ -f "$POLICY_MANIFEST" ]] || die "policy Job manifest not found: $POLICY_MANIFEST"
find "$POLICY_DIR" -maxdepth 1 -type f -name '*.json' -print -quit | grep -q . \
    || die "no policy JSON files found in $POLICY_DIR"

printf '=== installing the official Near-RT-RIC ===\n'
"$RIC_DEP_DIR/bin/install" -f "$OVERRIDE_FILE" "$@"

printf '=== installing A1 policy type definitions ===\n'
kubectl -n ricplt create configmap "$POLICY_CONFIGMAP" \
    --from-file="$POLICY_DIR" \
    --dry-run=client -o yaml | kubectl apply -f -

kubectl -n ricplt delete job "$POLICY_JOB" --ignore-not-found
kubectl -n ricplt apply -f "$POLICY_MANIFEST"
kubectl -n ricplt wait --for=condition=complete \
    --timeout="${POLICY_JOB_TIMEOUT:-10m}" job/"$POLICY_JOB"

printf 'A1 policy type installation completed\n'
