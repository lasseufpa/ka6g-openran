# Platform installer (`infra/`)

Builds the platform a scenario is deployed **onto**: machines → Kubernetes
cluster → storage → container registry → ChartMuseum → MCP server → InfluxDB →
near-RT RIC → non-RT RIC → (GPU operator → vLLM).

`runner/` deploys a *scenario* onto that platform. This package builds the
platform. Both are driven by one YAML file and both are `validate → plan →
render → apply`; neither one guesses.

---

## 1. Quick start

```bash
# from the repository root, with the repo virtualenv active
python -m infra validate -c infra/clusters/ka6g-lab.yaml   # read-only
python -m infra plan     -c infra/clusters/ka6g-lab.yaml   # read-only: steps + files
python -m infra preflight -c infra/clusters/ka6g-lab.yaml  # read-only: safe to run?
python -m infra apply    -c infra/clusters/ka6g-lab.yaml   # do it
python -m infra status   -c infra/clusters/ka6g-lab.yaml   # nodes, workloads, endpoints
```

`apply` asks for confirmation; `--yes` skips it, `--dry-run` prints every command
without running one, and `--only <step>` runs a single step (useful when a long
install stops half way).

Exit codes: `0` success, `1` a step failed, `2` invalid config, `3` preflight
refused.

### Sizing (measured, not guessed)

Two independent limits show up, and both were measured on the lab VMs.

**1. etcd fsync latency.** etcd fsyncs its WAL on every commit with a ~5 s
commit timeout. Measured with a 4 KB write+`fsync` loop on otherwise idle nodes:

| disk | `dd` 200 MB `oflag=direct` | 4 KB fsync median | verdict |
| --- | --- | --- | --- |
| SSD-backed | 1.0-1.2 GB/s | 2-18 ms | fine for etcd |
| throttled shared datastore | 2-6 MB/s | 60-420 ms | **unusable for etcd** |

On the slow disks the control plane came up and then died: `apply request took
too long` / `slow fdatasync` thousands of times in `journalctl -u etcd`, `/livez`
returned 500 while `/readyz` returned 200, and `cluster.yml` failed at the CNI
step with `failed to allocate IP: etcdserver: request timed out`. Nothing in the
config can fix that -- put etcd on a disk that can fsync.

**2. CPU for the non-RT RIC.** ONAP is ~18 JVMs. Sharing a 20-vCPU node with the
control plane is fatal: load reached 150, the kube-apiserver liveness probe
returned 500, kubelet restarted it, the restart re-triggered the JVM storm, and
the cluster locked up with `:6443` refusing connections -- and it came back in the
same state after a reboot, because the workloads restart with the node.

So: give `non_rt_ric` a node of its own with >= 32 GB RAM, and never co-locate it
with etcd/the API server. `components.*.nodes` is what makes that a one-line
change. A layout that worked on three VMs (20 vCPU/58 GB + 16 vCPU/32 GB +
16 vCPU/15 GB): control plane + etcd + registry alone on the big one,
`non_rt_ric` alone on the 32 GB one, `near_rt_ric` + ChartMuseum + MCP on the
small one, InfluxDB wherever it fits.

## 2. The two cluster descriptions

| File | What it is |
| --- | --- |
| `infra/clusters/ka6g-lab.yaml` | The template: three Ubuntu VMs, `apply` builds them into a cluster. Copy it for a new site. |
| `infra/clusters/ka6g-live.yaml` | The **running** testbed, described so it can be rebuilt. `protected: true` — `apply`/`destroy` refuse it. |

`--config` has no default: this repository describes more than one cluster, and
"the installer picked the other one" is precisely the mistake the whole design
guards against. Both `infra -c X validate` and `infra validate -c X` work.

### What a config says

```yaml
cluster:   name, kube_version (pinned), api_address, protected, inventory_dir, registry
ssh:       user, password | private_key, become_password, port
nodes:     <inventory hostname>: address, roles, gpu, cni_iface, node_labels
kubernetes: network_plugin, service_cidr, pod_cidr, ovn_iface, anonymous_auth, sysctl
components: chartmuseum, mcp_server, influxdb, grafana, near_rt_ric, non_rt_ric,
            gpu_operator, vllm[]
```

Three things are deliberate:

* **`kube_version` is required.** Kubespray's default is "the first version in
  its checksum table", so without a pin a submodule bump would silently change
  the cluster. `validate` checks the value against the pinned submodule.
* **`anonymous_auth` must be `true`.** Not a security preference: kubespray waits
  for the control plane with an unauthenticated `GET /healthz` that has to return
  200 (`roles/kubernetes/control-plane/handlers/main.yml`), and the same probe is
  used by the node-label, ansible, cluster_roles and preinstall roles. With
  `--anonymous-auth=false` every one of them is a 401 and `cluster.yml` fails
  **after** the API server is already up — measured on a real lab cluster. Access
  is still decided entirely by RBAC, so the exposure is `/healthz`, `/livez`,
  `/readyz` and `/version`. `validate` refuses `false` rather than letting an
  install die at the last control-plane step.
* **Every component takes `nodes: [..]`, a list.** A component can be spread over
  several machines, and a node added later needs no special case.
* **A node's name is its inventory hostname**, which kubespray turns into the
  Kubernetes node name (`kube_override_hostname`).

### Where placement comes from

The RIC and SMO charts expose no `nodeSelector` at all, so a component's
placement is enforced in three moves (`infra/placement.py`):

1. label each allowed node `ka6g.io/<component>: "true"` (and remove the label
   from nodes that are no longer listed);
2. taint every *other* node `ka6g.io/install-target:NoSchedule` while that
   component installs — the non-RT RIC uses `smo-storage`
   (`openebs.io/local`, `WaitForFirstConsumer`), whose PVs bind to whichever node
   the first pod lands on, and no later patch can move a bound volume;
3. merge `nodeSelector: {ka6g.io/<component>: "true"}` into every
   Deployment/StatefulSet/CronJob in the component's namespaces, so the placement
   survives a restart after the taint is removed.

Components whose charts *do* accept a nodeSelector (ChartMuseum, MCP, Influx,
Grafana, vLLM) get it as a value, so they are placed at creation time.

The taint in step 2 only makes sense *during* one component's install, so anything
found on a node when a component starts is stale by definition: `begin()` removes
leftovers before adding its own, and the `placement` step does the same for the
whole cluster. A run that is killed never reaches the `finally` that calls `end()`,
and the surviving taint otherwise surfaces later as a Job pod that is `Pending`
forever with `0/3 nodes are available: 3 node(s) had untolerated taint(s)`.

`smo-storage` and `local-path` volumes are node-bound: adding a node to a
component's list does not migrate existing data.

## 3. What `apply` does

| Step | Action |
| --- | --- |
| `bootstrap` | kubespray virtualenv + `pip install -r k8s/kubespray/requirements.txt` |
| `cluster` | `ansible-playbook -i <inventory> cluster.yml -b` in `k8s/kubespray` (30–60 min on fresh VMs) |
| `kubeconfig` | fetches `/etc/kubernetes/admin.conf`, retargets it at `cluster.api_address` |
| `storage` | declares the `local-storage` StorageClass `ric-dep` expects |
| `placement` | converges the `ka6g.io/*` node labels |
| `registry` | waits for the kubespray registry NodePort to answer `/v2/` |
| `chartmuseum` | deploys ChartMuseum (`registry` namespace, NodePort) |
| `chartmuseum-seed` | adds the `local` Helm repo and pushes `ric-common` 3.3.2 |
| `mcp-server` | installs the Kubernetes MCP server (read-only, `core` toolset) |
| `influxdb` | installs InfluxDB 2 and publishes the `platform/ka6g-platform` contract |
| `near_rt_ric` | runs `rics/near-rt-ric/install.sh` (ric-plt + A1 policy type 20008) |
| `non_rt_ric` | runs `rics/non-rt-ric/scripts/{pre-install,install}.sh` (ONAP + nonrtric + SMO) |
| `gpu-operator` | installs the NVIDIA GPU operator, waits for `nvidia.com/gpu` |
| `vllm-<name>` | installs one vLLM release per configured instance |
| `verify` | reports node and workload readiness |

The two RICs are installed by their own scripts, unmodified: the project's
patches and the `ka6g-flavour` override already wire the non-RT RIC's policy
management service to `service-ricplt-a1mediator-http.ricplt.svc:10000`, so the
pair is connected as soon as it exists. What the RIC install *does not* do — and
what this installer adds — is populate the ChartMuseum with `ric-common`, which
`ric-dep/bin/install` requires and never installs.

### The registry replaces `docker_registry/`

Kubespray already deploys a registry (`registry_enabled: true`), but by default
as `ClusterIP:5000` on an `emptyDir`, which is unreachable from outside and loses
its images with the pod. The generated inventory sets the three variables that
make it usable:

```yaml
registry_storage_class: local-path
registry_service_type: NodePort
registry_service_nodeport: 32000
```

That is why the old `docker_registry/local-registry.yaml` is gone: the endpoint
shape (`<node>:32000`) is unchanged, so `testbed.yaml` and the xApp `update.sh`
scripts keep working. Nodes also get a `containerd_registries_mirrors` entry for
that host, or pulling from a plain-HTTP registry fails as "image not found".

## 4. Why the live cluster cannot be hit by accident

Four independent guards: 

1. Every `kubectl`/`helm` call runs with `KUBECONFIG` and the
   `HELM_REPOSITORY_CONFIG` / cache / plugin paths redirected into
   `infra/generated/<cluster.name>/`, so the operator's `~/.kube/config` and
   `~/.config/helm` (where `local` points at the live ChartMuseum) are never
   read or written.
2. `preflight` requires the kubeconfig in use to be the one this installer
   fetched, and its server to be `cluster.api_address` or a declared node.
3. Once the API answers, it also requires the node list to match the config
   exactly — a kubeconfig that resolves to a different cluster is a hard failure.
4. `protected: true` makes `apply` and `destroy` refuse that config.

## 5. Generated output

| Path | Owner |
| --- | --- |
| `k8s/inventory/<cluster.name>/` | **tracked**. `hosts.yaml` + the seven `group_vars` files the installer owns. |
| `infra/generated/<cluster.name>/` | gitignored: kubeconfig, Helm repo/cache/plugins, venv, rendered values and manifests, `placement/desired.json`. |

The inventory is tracked on purpose: a reinstall is then reviewable as a git
diff, and `k8s/inventory/ka6g-cluster/` stops being hand-maintained. The
installer writes only the seven files it owns and leaves the rest of an
inventory directory (kubespray's inert cloud-provider/CNI templates) alone, and
it never rewrites `credentials/kubeadm_certificate_key.creds` — rewriting it
would invalidate the cluster's certificates.

`infra/render/inventory.py` restates kubespray's defaults for this reason; the
test `test_live_inventory_is_reproduced` asserts that rendering
`infra/clusters/ka6g-live.yaml` reproduces every key of the snapshot in
`tests/data/infra/ka6g-live/` with the same value.

## 6. Reinstalling the live cluster

`python -m infra render -c infra/clusters/ka6g-live.yaml` already regenerates
`k8s/inventory/ka6g-cluster/`. Before an actual reinstall, two live objects that
predate this installer have to be removed by hand, because the generated
inventory now owns what they occupy:

```bash
# the hand-made registry would collide with kubespray's NodePort 32000
kubectl -n registry delete deployment docker-registry service docker-registry-service
```

ChartMuseum and InfluxDB are idempotent under the installer (same namespaces,
same NodePorts); the RIC scripts create their own namespaces.

## 7. Adding a GPU node and vLLM

1. Put the machine in `nodes` with `gpu: true`.
2. Add one `vllm` entry per served model; `nodes` lists the GPU machines it may
   use.
3. Leave `gpu_operator` out: enabling vLLM enables it implicitly (the chart
   hardcodes `runtimeClassName: nvidia` and needs `nvidia.com/gpu`).
4. `gpu_model` is optional. Without it the installer reads
   `nvidia.com/gpu.product` from the target node at apply time; an offline
   `render` requires it, because the chart's node affinity matches on that value
   and an empty list schedules the pod nowhere.

Each instance gets its own namespace (`vllm-<name>`): the chart hardcodes its
Deployment selector to `environment: test`/`release: test`, so two releases in
one namespace would adopt each other's pods. `node_port` is optional — without
it the instance is ClusterIP-only (port-forward).

## 8. Layout

```
infra/
├── clusters/            # one file per cluster
├── config.py            # schema + cross-section validation
├── render/              # pure functions: config -> files
│   ├── inventory.py     # the 7 kubespray files
│   ├── chartmuseum.py  mcp.py  influx.py  vllm.py  gpu.py  storage.py
│   └── placement.py     # desired node labels / namespaces
├── placement.py         # label, taint and patch (live operations)
├── steps.py             # the ordered install/destroy plan
├── ssh.py               # ansible-based remote access (password SSH, kubeconfig fetch)
├── preflight.py         # read-only safety checks
├── status.py            # nodes, workloads, endpoints
└── generated/           # gitignored build output
```

Tests: `python -m pytest tests/test_infra_*.py -q`.

## 9. Troubleshooting

| Symptom | Cause |
| --- | --- |
| `Can't locate the ric-common helm package in the local repo` | the `chartmuseum-seed` step did not run, or it used a different Helm repo config. Re-run `apply --only chartmuseum-seed`. |
| A RIC pod stays `Pending` with `node(s) had untolerated taint` | a previous run died before removing the placement taint. `apply` now clears any leftover `ka6g.io/install-target` at the `placement` step and again before each component install, so a re-run repairs it; `verify` warns when a node still carries one. |
| `kubectl wait --for=condition=complete job/ka6g-a1-policy-types` sits past its `--timeout` | `kubectl wait` does not honour its own deadline once the API server starts refusing its watch (`cannot watch resource "jobs"`). Every `Runner.run` call that can block therefore also takes a parent-side `timeout`; the policy-type wait is bounded by `POLICY_JOB_DEADLINE`. |
| Non-RT RIC pods `Pending` with a volume node-affinity error | it was installed on a node other than the one its PV was bound to. Delete the PVCs/PVs in that namespace and re-run `apply --only non_rt_ric`. |
| `image not found` for an image you pushed to `:32000` | containerd does not allow plain HTTP for that host. Check `containerd_registries_mirrors` in `group_vars/all/all.yml` and re-run `cluster.yml`. |
| `cluster.yml` fails at `Control plane \| wait for the apiserver to be running` | `kubernetes.anonymous_auth: false`. Kubespray probes `/healthz` without credentials and requires 200; the API server is fine (it answers 401). `validate` now refuses that value. |
| `wait for the apiserver` fails with `Connection refused` for exactly 60 retries, then the cluster works | the API server simply took longer than `control_plane_health_retries`; re-run `apply --only cluster` — the playbook is idempotent. |
| A re-run fails at `Wait for new control plane nodes to be Ready` with `cni plugin not initialized` | the previous run aborted *before* the CNI was installed, and on a re-run kubespray checks node readiness before it reinstalls the CNI. Install the CNI alone, then re-run: `cd k8s/kubespray && <venv>/bin/ansible-playbook -i <inventory> cluster.yml -b --tags network`, then `python -m infra apply --only cluster`. |
| The API server crash-loops every ~4.7 minutes (8 failed probes) and `/livez` returns **401** | the static pod manifest still carries `--anonymous-auth=False` from an earlier run: kubespray rewrites `kubeadm-config.yaml` but kubeadm skips re-rendering the manifests once the cluster is initialised. Fix: `sudo kubeadm init phase control-plane apiserver --config /etc/kubernetes/kubeadm-config.yaml` (a fresh install never hits this). |
| `helm ... another operation (install/upgrade/rollback) is in progress` | a previous `--wait` was interrupted and the release is stuck in `pending-install`. `helm -n <ns> uninstall <release>`, then re-run the step. |
| `Error: open .../helm/repository/local-index.yaml: no such file` or `required Helm plugin not found: cm-push` | the scoped Helm cache/plugins under `infra/generated/<name>/helm/` were deleted. The RIC installers push with `helm cm-push <chart> <repo-name>`, which needs both the index at `$HELM_CACHE_HOME/repository/` and the plugin. Repair with `apply --only chartmuseum-seed` (it installs the plugin even when the chart is already published). |
| InfluxDB pod in `CrashLoopBackOff`, log shows `/docker-entrypoint-initdb.d/init.sh` failing | the values still contain `initScripts`. The chart runs them during setup, when the real server has not bound 8086 (a temporary one is on :9999), so they fail and the entrypoint wipes the data directory on each retry. The installer no longer renders `initScripts`; `helm -n database uninstall influxdb2`, re-render and re-run. |
| `kubectl` inside the installer talks to the wrong cluster | it cannot: it uses `infra/generated/<name>/kubeconfig` only. `infra preflight` prints the resolved path and the observed node list. |
| `Error: temporary override target already exists: .../it-dep/smo-install/helm-override/ka6g-flavour` | a previous `non_rt_ric` run was killed, so the installer's EXIT trap never removed its temporary copy of the flavour. Clearing it now happens automatically when the step fails; to repair by hand: `rm -rf rics/non-rt-ric/it-dep/smo-install/helm-override/ka6g-flavour` **and** `git -C rics/non-rt-ric/it-dep checkout -- smo-install/scripts` (the same run leaves both patches applied, and the script then rejects the dirty worktree). The real config lives in `rics/non-rt-ric/overrides/`, never in `it-dep`. |
| `onap-strimzi-entity-operator not found. Retry n/60`, then the `onap` namespace never gets pods | race: the `onap-strimzi` subchart was applied before the `strimzi-kafka-operator` release had established the `Kafka` CRDs, so it died with `ensure CRDs are installed first`. The ONAP deploy plugin hides that error (see below). Re-run `apply --only non_rt_ric` -- once `kubectl get crd kafkas.kafka.strimzi.io` reports `Established=True` the gate passes immediately. |
| An ONAP subchart is missing but the install reported success | the ONAP `helm deploy` plugin redirects helm to a log file, ignores the exit code and always echoes `release "<x>" deployed`. Read the real error from `~/.local/share/helm/plugins/deploy/cache/onap/logs/<release>.log`. Its `check_for_dep` also runs `exit 1` in a subshell, so a timed-out wait does not stop the parent. |
| `/A1-P/v2/policytypes` on the near-RT RIC returns `[]` even though the install Job reported `Complete` | the Job is applied by `near-rt-ric/install.sh` **before** the placement rollout, and the rollout recreates `statefulset-ricplt-dbaas-server`, which keeps the policy types in its container filesystem (the StatefulSet has no volume for them, not even an `emptyDir`). The installer now re-applies the Job after patching, so a fresh install is fine; on an older cluster: `kubectl -n ricplt delete job ka6g-a1-policy-types --ignore-not-found && kubectl -n ricplt apply -f rics/near-rt-ric/policy-installer/job.yaml && kubectl -n ricplt wait --for=condition=complete job/ka6g-a1-policy-types`. |
| Load climbs into the hundreds, `kubectl` gets `connection refused` on `:6443`, memory is fine | CPU starvation, not OOM. `non_rt_ric` is sharing a node with etcd/the API server. Move it off (`components.non_rt_ric.nodes`) and re-apply. |
| `smo/minio-0` or `smo/minio-client` in `ImagePullBackOff` with `not found` | MinIO left Docker Hub (`minio/minio` is 404) and `quay.io/minio/*` and the O-RAN/ONAP Nexus mirrors all refuse anonymous pulls — the o-ran-sc `minio/minio` repo exists with **zero tags**, and the ONAP one only has stale tag metadata whose manifests are gone. The flavour therefore points the minio subchart at `bitnamilegacy` (`nexusProxyRepo: docker.io` + pinned tags). If you re-point it, keep the override on the *minio subchart*: setting `global.nexusProxyRepo` moves every SMO image and breaks the ones that only exist on o-ran-sc. |
