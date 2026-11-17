# Near-RT-RIC

This directory contains the integration layer for the O-RAN
Near Real-Time RIC platform. The official OSC implementation is kept in the
`ric-dep/` Git submodule.

## Layout

- `ric-dep/`: official OSC `ric-plt/ric-dep` repository. Treat this as an
  upstream submodule.
- `install.sh`: installs the official RIC and then installs the project policy
  types.
- `uninstall.sh`: removes the policy installer resources and calls the official
  RIC uninstaller.
- `overrides/`: Helm recipe files passed to the official installer.
- `policies/`: JSON A1 policy type definitions.
- `policy-installer/job.yaml`: standalone Kubernetes Job used to register the
  policy definitions.
- `policy-installer/README.md`: policy-specific details.

## Prerequisites

The scripts perform write operations against the Kubernetes cluster. Before
running them, confirm that:

- `kubectl` is configured for the intended cluster and has permission to manage
  the `ricplt`, `ricinfra`, and `ricxapp` namespaces.
- `helm` is installed and configured as required by the official installer.
- `ric-dep/` is initialized and contains executable `bin/install` and
  `bin/uninstall` scripts.

### Helm chart repositories

The project `install.sh` wrapper does not install ChartMuseum, configure Helm
repositories, or publish charts. Those are prerequisites that must be prepared
separately. The official `ric-dep/bin/install` script expects a Helm repository
named `local` containing the `ric-common` chart, and runs `helm dep build` for
the RIC component charts. Ensure any other repositories required by the selected
recipe are also configured for the same user running the installer.

Make sure the ChartMuseum endpoint is reachable from the machine running Helm.
Configure or update the Helm repository named `local` to point to it. Install
the ChartMuseum push plugin if `helm cm-push` is not already available:

```bash
helm repo add local http://<chartmuseum-host>:<nodeport> --force-update
helm repo update local
helm plugin list
```

The official installer checks that `local` contains `ric-common`. If the chart
is missing, package it from the `ric-dep` submodule and push it to ChartMuseum:

```bash
helm package \
  rics/near-rt-ric/ric-dep/ric-common/Common-Template/helm/ric-common \
  --destination /tmp
helm cm-push /tmp/ric-common-3.3.2.tgz local
helm repo update local
helm search repo local/ric-common --versions
```

If `helm cm-push` is unavailable, install the plugin with
`helm plugin install https://github.com/chartmuseum/helm-push`. The final search
should list `ric-common` version `3.3.2`. Use the same user account for these
commands and `install.sh`, because Helm repository configuration is per-user.
Running the RIC installer will not install ChartMuseum or populate an empty
repository. Configure any other Helm repositories required by the selected
recipe as well.

## Install

Place policy type JSON files in `policies/`. Each file must contain a top-level
`policy_type_id` value. The default recipe is:

```text
overrides/example_recipe_oran_m_release.yaml
```

Run the project wrapper from the repository root:

```bash
./rics/near-rt-ric/install.sh
```

This is a write operation. The wrapper:

1. Verifies Helm, kubectl, the official installer, the recipe, and at least one
   policy JSON file.
2. Runs `ric-dep/bin/install -f <recipe>`.
3. Creates the `ka6g-a1-policy-types` ConfigMap in `ricplt`.
4. Creates the `ka6g-a1-policy-types` Job.
5. Waits up to `POLICY_JOB_TIMEOUT` (default `10m`) for the Job to complete.

Use another recipe without editing the wrapper:

```bash
OVERRIDE_FILE=./rics/near-rt-ric/overrides/my-recipe.yaml \
  ./rics/near-rt-ric/install.sh
```

Additional arguments are forwarded to the official installer. The policy Job
uses the internal A1 Mediator Service:

```text
http://service-ricplt-a1mediator-http.ricplt.svc.cluster.local:10000
```

## Uninstall

Run:

```bash
./rics/near-rt-ric/uninstall.sh
```

This is destructive. It first removes the project-owned policy Job and
ConfigMap, then calls `ric-dep/bin/uninstall`. The official script removes the
RIC Helm releases and deletes the configured RIC namespaces, including the
usual `ricplt`, `ricinfra`, and `ricxapp` namespaces.

## Operational notes

- Do not edit files inside `ric-dep`; keep project changes in this directory.
- The wrapper expects the official A1 Mediator HTTP Service to expose port
  `10000` in `ricplt`.
- The policy Job is independent of the official Helm release. The namespace
  deletion performed by the official uninstaller also removes it, but the
  wrapper deletes it explicitly first.
