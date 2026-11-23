#!/usr/bin/env bash

set -Eeuo pipefail

command -v kubectl >/dev/null 2>&1 || {
    echo "Error: required command not found: kubectl" >&2
    exit 1
}

collect_bound_pvs() {
    local namespace="$1"

    kubectl get pv -o jsonpath='{range .items[?(@.spec.claimRef.namespace=="'"$namespace"'")]}{.metadata.name}{"\n"}{end}' 2>/dev/null
}

remove_onap_finalizers() {
    local resource object

    # Do not let an absent MariaDB operator webhook block cleanup updates.
    if ! kubectl get service mariadb-operator-webhook -n mariadb-operator >/dev/null 2>&1; then
        kubectl delete validatingwebhookconfiguration mariadb-operator-webhook --ignore-not-found
    fi

    for resource in \
        kafkatopics.kafka.strimzi.io \
        grants.k8s.mariadb.com \
        users.k8s.mariadb.com; do
        while read -r object; do
            [[ -z "$object" ]] || kubectl patch "$object" \
                -n onap \
                --type=json \
                -p='[{"op":"remove","path":"/metadata/finalizers"}]'
        done < <(kubectl get "$resource" -n onap --ignore-not-found -o name)
    done
}

ONAP_BOUND_PVS=$( {
    collect_bound_pvs onap
    collect_bound_pvs strimzi-system
    collect_bound_pvs mariadb-operator
} | sort -u )

# Request topic deletion, then remove controller finalizers if the operators are absent.
kubectl delete kafkatopics --all -n onap --ignore-not-found --wait=false
remove_onap_finalizers

kubectl delete namespace \
    onap \
    nonrtric \
    smo \
    network \
    tests \
    --ignore-not-found \
    --wait=true \
    --timeout=15m

kubectl delete namespace \
    strimzi-system \
    mariadb-operator \
    --ignore-not-found \
    --wait=true \
    --timeout=15m

if [[ -n "$ONAP_BOUND_PVS" ]]; then
    while read -r volume; do
        [[ -n "$volume" ]] && kubectl delete pv "$volume" --ignore-not-found
    done <<< "$ONAP_BOUND_PVS"
fi

echo "Uninstallation completed. Bound PV objects for ONAP and its operators were deleted."
