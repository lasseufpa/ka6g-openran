# Non-RT-RIC and SMO

This directory contains the integration layer for the O-RAN
Non-Real-Time RIC platform and its SMO installation. The official OSC source is
kept in the `it-dep/` Git submodule. The scripts apply temporary
patches around that upstream installer and remove those patches when they exit.

## Layout

- `it-dep/`: official OSC `ric-plt/it-dep` repository and SMO installer.
- `scripts/pre-install.sh`: prepares Helm plugins, repositories, and local
  charts required by the installation.
- `scripts/install.sh`: applies the project patches and installs the ONAP,
  NONRTRIC, and SMO components.
- `scripts/uninstall.sh`: deletes the namespaces used by ONAP, NONRTRIC, SMO,
  simulators, tests, and their supporting operators.
- `overrides/ka6g-flavour/`: project-specific ONAP and NONRTRIC configuration.
- `patches/`: checked-in diffs applied temporarily to upstream installer files.

## Prerequisites

The scripts perform write operations against both the Kubernetes cluster and
some local Git submodules. Before running them, verify that:

- `kubectl`, `git`, and `helm` are installed as required by the selected
  script.
- kubectl points to the intended cluster and has permission to create or remove
  namespaces, Helm releases, storage resources, and workloads.
- `it-dep/` is initialized and `it-dep/smo-install/` exists.
- The SMO repository worktree is clean. The install and uninstall scripts
  intentionally refuse to patch a dirty worktree.
- Required container registries, Helm repositories, storage classes, and node
  labels are available.
- The override values match the versions and charts present in `it-dep`.


## Preparation

Run the preparation script before installation:

```bash
./rics/non-rt-ric/scripts/pre-install.sh
```

This is a write operation. It may:

- Install the upstream Helm `deploy` and `undeploy` plugins when missing.
- Add and update the ORAN, Strimzi, OpenEBS, and MariaDB Helm repositories.
- Download the Strimzi Kafka Operator `0.45.1` chart from the official Strimzi
  repository when it is not already present in ChartMuseum, stage it in a
  temporary directory, and push it to the local ChartMuseum repository used by
  dev-mode installation. The downloaded archive is removed afterward.
- Build the upstream Layer 1 charts.
- Temporarily apply `patches/deploy-plugin.diff` while installing the deploy
  plugin, then reverse it.

The script leaves the `it-dep` worktree clean after the plugin patch is
reversed. It does not install the full SMO by itself.

The local ChartMuseum repository has **no default** -- it is a NodePort on your
own cluster. `python -m infra` sets it automatically; for a manual run, export
it:

```bash
LOCAL_CHARTMUSEUM_URL=http://<chartmuseum-host>:<node-port> ./scripts/pre-install.sh
```

To use another Strimzi version, set `STRIMZI_OPERATOR_VERSION`. The matching
chart package is downloaded temporarily and uploaded to ChartMuseum. The
`smo-install` directory is not used to store the downloaded archive.

## Installation

At `non-rt-ric/` directory, run:

```bash
./scripts/install.sh
```

This is a write operation. The script:

1. Copies `overrides/ka6g-flavour/` into the upstream temporary override path.
2. Creates an empty `onap-flavour-config.yaml` if the override does not provide
   one.
3. Verifies that the upstream SMO worktree is clean.
4. Applies `scripts-layer-2.patch` and `scripts-sub-scripts.patch`.
5. Runs the upstream command:

   ```bash
   cd it-dep/smo-install/scripts/layer-2
   ./2-install-oran.sh ka6g-flavour dev
   ```

6. Removes the temporary override and reverses both patches through an EXIT
   trap, including when installation fails.

The patches provide the project-specific behavior for Strimzi chart selection,
namespace workload labels, chart repository fallback, timing between NONRTRIC
and SMO installation, and protected shared-storage cleanup.

For a different flavour, update the project-owned override directory and the
`OVERRIDE_NAME`/override selection in the wrapper rather than editing the
upstream submodule directly.

## Uninstallation

At `non-rt-ric/` directory, run:

```bash
./scripts/uninstall.sh
```

This directly deletes these namespaces with `kubectl`:

```text
onap strimzi-system mariadb-operator nonrtric smo network tests
```

The command uses `--ignore-not-found`, waits for namespace deletion, and has a
fifteen-minute timeout. It does not explicitly delete PVs, OpenEBS, the SMO
storage class, or local storage directories. Namespace deletion does remove
namespaced resources, including PVCs; the StorageClass reclaim policy can
determine whether the underlying storage is subsequently deleted.

## Safety and recovery

- Do not run install and uninstall concurrently; both temporarily modify the
  same upstream worktree.
- The uninstall script does not modify the upstream Git worktree or apply
  patches.
- Namespace deletion is a write operation and is not reversible through the
  script. Review the active context and storage policy first.
