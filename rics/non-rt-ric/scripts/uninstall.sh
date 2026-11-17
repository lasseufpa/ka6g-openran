#!/usr/bin/env bash

set -Eeuo pipefail

command -v kubectl >/dev/null 2>&1 || {
    echo "Error: required command not found: kubectl" >&2
    exit 1
}

kubectl delete namespace \
    onap \
    strimzi-system \
    mariadb-operator \
    nonrtric \
    smo \
    network \
    tests \
    --ignore-not-found \
    --wait=true \
    --timeout=15m

echo "Uninstallation completed. PV objects and shared storage were not explicitly deleted."
