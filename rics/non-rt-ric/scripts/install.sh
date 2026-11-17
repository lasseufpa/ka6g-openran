#!/usr/bin/env bash

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
NONRTRIC_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)
IT_DEP_DIR="$NONRTRIC_DIR/it-dep"
SMO_INSTALL_DIR="$IT_DEP_DIR/smo-install"
PATCH_DIR="$NONRTRIC_DIR/patches"
OVERRIDE_SOURCE="$NONRTRIC_DIR/overrides/ka6g-flavour"
OVERRIDE_NAME=ka6g-flavour
OVERRIDE_TARGET="$SMO_INSTALL_DIR/helm-override/$OVERRIDE_NAME"

LAYER_2_PATHS=(
    scripts/layer-2/2-install-oran.sh
)
SUB_SCRIPTS_PATHS=(
    scripts/sub-scripts/clean-up.sh
    scripts/sub-scripts/install-nonrtric.sh
    scripts/sub-scripts/install-onap.sh
    scripts/sub-scripts/install-smo.sh
    scripts/sub-scripts/preconfigure-smo.sh
    scripts/sub-scripts/uninstall-cicd.sh
    scripts/sub-scripts/uninstall-nonrtric.sh
    scripts/sub-scripts/uninstall-onap.sh
    scripts/sub-scripts/uninstall-simulators.sh
    scripts/sub-scripts/uninstall-smo.sh
)

LAYER_2_PATCH="$PATCH_DIR/scripts-layer-2.patch"
SUB_SCRIPTS_PATCH="$PATCH_DIR/scripts-sub-scripts.patch"

LAYER_2_PATCH_APPLIED=false
SUB_SCRIPTS_PATCH_APPLIED=false
OVERRIDE_CREATED=false

die() {
    echo "Error: $*" >&2
    exit 1
}

require_clean_worktree() {
    local repository=$1

    if ! git -C "$repository" diff --quiet || ! git -C "$repository" diff --cached --quiet; then
        die "refusing to patch a dirty worktree: $repository"
    fi
}

require_patch_changes() {
    local patch_name=$1
    shift 
    local path
    local unchanged=() 

    for path in "$@"; do 
        if git -C "$SMO_INSTALL_DIR" diff --quiet -- "$path"; then
            unchanged+=("$path")
        fi
    done

    if [[ "${#unchanged[@]}" -gt 0 ]]; then 
        printf 'Error: %s reported success, but these files were not modified:\n' "$patch_name" >&2
        printf '  %s\n' "${unchanged[@]}" >&2
        exit 1
    fi
}

cleanup() {
    local cleanup_status=0

    if [[ "$OVERRIDE_CREATED" == true ]]; then
        rm -rf -- "$OVERRIDE_TARGET" || cleanup_status=1
    fi

    if [[ "$SUB_SCRIPTS_PATCH_APPLIED" == true ]]; then
        git -C "$IT_DEP_DIR" apply --reverse --directory=smo-install "$SUB_SCRIPTS_PATCH" || cleanup_status=1
        echo "Reversed sub-scripts patch"
    fi
    if [[ "$LAYER_2_PATCH_APPLIED" == true ]]; then
        git -C "$IT_DEP_DIR" apply --reverse --directory=smo-install "$LAYER_2_PATCH" || cleanup_status=1
        echo "Reversed layer-2 patch"
    fi
    if [[ "$cleanup_status" -ne 0 ]]; then
        echo "Error: cleanup failed; inspect the affected worktrees." >&2
        return "$cleanup_status"
    fi
}

trap cleanup EXIT # Ensure cleanup is called on script exit, even if it fails

command -v git >/dev/null 2>&1 || die "required command not found: git"
command -v kubectl >/dev/null 2>&1 || die "required command not found: kubectl"

[[ -d "$SMO_INSTALL_DIR" ]] || die "missing it-dep/smo-install directory"
[[ -d "$OVERRIDE_SOURCE" ]] || die "missing override directory: $OVERRIDE_SOURCE"
[[ -f "$OVERRIDE_SOURCE/oran-flavour-config.yaml" ]] || die "missing oran-flavour-config.yaml"

if [[ -e "$OVERRIDE_TARGET" ]]; then
    die "temporary override target already exists: $OVERRIDE_TARGET"
fi
cp -a -- "$OVERRIDE_SOURCE" "$OVERRIDE_TARGET"
OVERRIDE_CREATED=true
if [[ ! -f "$OVERRIDE_TARGET/onap-flavour-config.yaml" ]]; then
    printf '{}\n' > "$OVERRIDE_TARGET/onap-flavour-config.yaml" # Create an empty onap-flavour-config.yaml if it doesn't exist
fi

require_clean_worktree "$SMO_INSTALL_DIR"
git -C "$IT_DEP_DIR" apply --check --directory=smo-install "$LAYER_2_PATCH"
git -C "$IT_DEP_DIR" apply --check --directory=smo-install "$SUB_SCRIPTS_PATCH"
git -C "$IT_DEP_DIR" apply --directory=smo-install "$LAYER_2_PATCH"
require_patch_changes "layer-2 patch" "${LAYER_2_PATHS[@]}"
LAYER_2_PATCH_APPLIED=true
echo "Applied layer-2 patch"
git -C "$IT_DEP_DIR" apply --directory=smo-install "$SUB_SCRIPTS_PATCH"
require_patch_changes "sub-scripts patch" "${SUB_SCRIPTS_PATHS[@]}"
SUB_SCRIPTS_PATCH_APPLIED=true
echo "Applied sub-scripts patch"

echo "Installing non-rt-ric..."
(cd "$SMO_INSTALL_DIR/scripts/layer-2" && ./2-install-oran.sh "$OVERRIDE_NAME" dev)

echo "Installation completed. Temporary overrides and patches will now be removed."
