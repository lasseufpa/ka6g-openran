#!/usr/bin/env bash

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
NONRTRIC_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)
SMO_INSTALL_DIR="$NONRTRIC_DIR/it-dep/smo-install"
ONAP_OOM_DIR="$SMO_INSTALL_DIR/onap_oom"
PATCH_DIR="$NONRTRIC_DIR/patches"
DEPLOY_PATCH="$PATCH_DIR/deploy-plugin.diff"
DEPLOY_PATCH_APPLIED=false
STRIMZI_OPERATOR_VERSION=${STRIMZI_OPERATOR_VERSION:-0.45.1}
# No site default on purpose: ChartMuseum is a NodePort on whatever cluster you
# are installing into.  `python -m infra` always sets this; a manual run has to
# export it (see the README).
LOCAL_CHARTMUSEUM_URL=${LOCAL_CHARTMUSEUM_URL:-}
STRIMZI_TEMP_DIR=

die() {
    echo "Error: $*" >&2
    exit 1
}

has_helm_plugin() {
    helm plugin list 2>/dev/null | awk -v plugin="$1" '$1 == plugin { found = 1 } END { exit !found }'
}

add_helm_repo() {
    local name=$1
    local url=$2

    if helm repo list 2>/dev/null | awk -v repo="$name" '$1 == repo { found = 1 } END { exit !found }'; then
        echo "Helm repository '$name' already exists."
    else
        helm repo add "$name" "$url"
    fi
}

ensure_strimzi_chart_local() {
    local temporary_chart

    [ -n "$LOCAL_CHARTMUSEUM_URL" ] \
        || die "LOCAL_CHARTMUSEUM_URL is not set (e.g. http://<node-address>:32085); 'python -m infra' sets it automatically"
    helm plugin list 2>/dev/null | awk '$1 == "cm-push" { found = 1 } END { exit !found }' \
        || die "required Helm plugin not found: cm-push"
    add_helm_repo local "$LOCAL_CHARTMUSEUM_URL"

    if helm show chart local/strimzi-kafka-operator --version "$STRIMZI_OPERATOR_VERSION" >/dev/null 2>&1; then
        echo "Strimzi chart version $STRIMZI_OPERATOR_VERSION already exists in local ChartMuseum."
        return
    fi

    STRIMZI_TEMP_DIR=$(mktemp -d)
    temporary_chart="$STRIMZI_TEMP_DIR/strimzi-kafka-operator-helm-3-chart-$STRIMZI_OPERATOR_VERSION.tgz"
    echo "Downloading Strimzi Kafka Operator chart version $STRIMZI_OPERATOR_VERSION..."
    helm pull strimzi/strimzi-kafka-operator \
        --version "$STRIMZI_OPERATOR_VERSION" \
        --destination "$STRIMZI_TEMP_DIR"
    [[ -f "$temporary_chart" ]] || die "helm pull did not produce the expected chart: $temporary_chart"

    echo "Uploading Strimzi chart to local ChartMuseum..."
    helm cm-push "$temporary_chart" local
    rm -rf -- "$STRIMZI_TEMP_DIR"
    STRIMZI_TEMP_DIR=
}

cleanup() {
    if [[ -n "$STRIMZI_TEMP_DIR" ]]; then
        rm -rf -- "$STRIMZI_TEMP_DIR"
    fi
    if [[ "$DEPLOY_PATCH_APPLIED" == true ]]; then
        git -C "$ONAP_OOM_DIR" apply --reverse "$DEPLOY_PATCH" || {
            echo "Error: failed to reverse the deploy plugin patch." >&2
            return 1
        }
    fi
}

trap cleanup EXIT

for command_name in git helm; do
    command -v "$command_name" >/dev/null 2>&1 || die "required command not found: $command_name"
done

[[ -d "$SMO_INSTALL_DIR" ]] || die "missing it-dep/smo-install directory"
[[ -d "$ONAP_OOM_DIR" ]] || die "missing it-dep/smo-install/onap_oom directory"

echo "Checking Helm plugins..."
if ! has_helm_plugin deploy; then
    if ! git -C "$ONAP_OOM_DIR" diff --quiet || ! git -C "$ONAP_OOM_DIR" diff --cached --quiet; then
        die "refusing to patch a dirty worktree: $ONAP_OOM_DIR"
    fi
    git -C "$ONAP_OOM_DIR" apply --check "$DEPLOY_PATCH"
    git -C "$ONAP_OOM_DIR" apply "$DEPLOY_PATCH"
    DEPLOY_PATCH_APPLIED=true
    helm plugin install "$ONAP_OOM_DIR/kubernetes/helm/plugins/deploy"
    git -C "$ONAP_OOM_DIR" apply --reverse "$DEPLOY_PATCH"
    DEPLOY_PATCH_APPLIED=false
fi

if ! has_helm_plugin undeploy; then
    helm plugin install "$ONAP_OOM_DIR/kubernetes/helm/plugins/undeploy"
fi

add_helm_repo oran-snapshot https://nexus3.o-ran-sc.org/repository/helm.snapshot/
add_helm_repo oran-release https://nexus3.o-ran-sc.org/repository/helm.release/
add_helm_repo strimzi https://strimzi.io/charts/
add_helm_repo openebs https://openebs.github.io/openebs
add_helm_repo mariadb-operator https://helm.mariadb.com/mariadb-operator
helm repo update

ensure_strimzi_chart_local

echo "Building charts..."
(cd "$SMO_INSTALL_DIR/scripts/layer-1" && ./1-build-all-charts.sh)

echo "Pre-installation completed. Charts are ready for installation."
