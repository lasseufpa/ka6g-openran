# Scenario runner

Deploys a ka6g mobile network onto a Kubernetes cluster from a single
site-specific file. It replaces the hand-run `helm`/`kubectl` sequences in the
component READMEs with a declarative description of *what* should be running.

```
transport (optional, one) -> cores (1..n) -> gNBs (1..n) -> xApps (one set) -> Argo (one)
```

Only the **cores** and the **gNBs** can have multiple instances. The transport
network, the RIC xApps and the Argo loop are singletons — each gNB/core pair is
attached to its own node triad inside the one emulated fabric, so pairs take
different paths.

## Quick start

```bash
cp testbed.example.yaml testbed.yaml     # then edit it for your cluster
python -m runner validate                # parse + cross-check the file
python -m runner plan                    # read-only: address plan + every command
python -m runner preflight               # read-only: is it valid for THIS cluster
python -m runner apply                   # converge the cluster
python -m runner status                  # what Argo says
```

`plan`, `preflight` and `status` never mutate the cluster. `apply` prints the
plan first and asks for confirmation unless `--yes` is given.

| Command | Writes? | Purpose |
| --- | --- | --- |
| `validate` | no | Config errors, with the offending key path |
| `plan` | no (prints only) | Derived addresses, artifacts and the exact command list |
| `render` | local files | Write the generated values/NADs/topology to `runner/generated/` |
| `preflight` | no | Config-vs-cluster checks (see below) |
| `apply` | **yes** | Preflight, render, then execute the steps |
| `status` | no | Argo workflow history and CronWorkflow state |
| `destroy` | **yes** | Reverse-order teardown (namespaces and PVCs are kept) |

Useful flags: `--config PATH`, `--out DIR`, `--only STEP` (repeatable),
`--dry-run`, `--yes`, `--skip-preflight`, `--offline` (no cluster queries).

## `testbed.yaml`

Only what is genuinely site specific:

| Key | Meaning |
| --- | --- |
| `cluster.registry` | Local registry the nodes pull from (`host:port`) |
| `cluster.access_ip` | Address users reach NodePorts on. Defaults to the registry host |
| `cluster.argo_node` | Node that runs the Argo step pods |
| `cluster.influx_bucket` | InfluxDB bucket the xApps write to (default `ran_metrics`). Stated, not discovered — see the note below |
| `nodes.<name>` | Hardware facts, **once per node**: `cni_iface`, and `nics` (host NIC prep and PTP, keyed by PF — below). Radio hardware is **not** here |
| `nodes.<name>.nics.<iface>.ptp` | Makes **that interface** a PTP port: `role`, `domain`, `transport`, `profile`, `clock_class` (transmitter only), `offset_limit_ns` (receiver only), `ntp_assist`. Deployed as a `ptp-<node>` step before the gNB (below) |
| `transport.enabled` | Deploy Mininet + ONOS. `false` removes the step entirely |
| `transport.namespace` / `.node` | Where it runs |
| `cores[]` | `id`, `namespace`, `control_node` (AMF/SMF/NRF/… and the N2 macvlan), `upf_node` (the UPF and the N3 macvlan; defaults to `control_node`), optional `transport` (default: follow `transport.enabled`) |
| `gnbs[]` | `id`, `namespace`, `node`, **`core`** (the link), `radio`, and the selectors `kind` / `split` / `radio.frontend` (see below) |
| `xapps` | `[kpm, ccc]` (order is normalised: KPM first) |
| `nori` | Optional ns-3 radio: `enabled`, `namespace` (default `ran`), `node`, `command`/`args` (the scenario invocation) |
| `argo.enabled` / `.cron` | Install the ops loop; enable the reconcile loop |
| `argo.schedule` | How often the loop runs. Cron: `"*/10 * * * *"` (default), `"0 * * * *"`, or `@hourly` / `@every 10m` |
| `argo.deadline_seconds` | Hard ceiling on ONE run (default 540). Rendered into both the WorkflowTemplate and the CronWorkflow; must stay below the tick |

`gnbs[].core` is the only wiring you write. It decides the AMF address, the NAD
set and the routes. A gNB never states its transport mode — it inherits its
core's.

**Why `cluster.influx_bucket` is stated and not discovered.** The InfluxDB chart
exposes `adminUser.bucket`, but that is the admin account's *default* bucket — on
this testbed a bucket literally called `default` — not the bucket the xApps,
their descriptor templates and the `initScripts` use. The runner used to mirror
it, so every xApp was handed `INFLUX_BUCKET=default`: the write succeeded (that
bucket exists), 53 581 KPM points landed in the wrong place and nothing
reported an error — the xApp gate reads `XAPP_HEALTH` from the pod log, which
is bucket-agnostic. The bucket is now stated here (default `ran_metrics`), and
`resolve()` never reads it from the release values. Override per run with
`KA6G_INFLUX_BUCKET`.

### gNB flavours: `kind`, `split`, `radio.frontend`

What runs in a `gnbs[]` entry is three independent choices, all defaulting to
the current deployment:

| selector | values | what it decides |
| --- | --- | --- |
| `kind` | `ocudu`, `oai` | the gNB **software**: chart, image, config-file format, Deployment name |
| `split` | `monolithic`, `cu-du` | where the CU/DU boundary is; `cu-du` needs F1 addressing and a second Deployment |
| `radio.frontend` | `oran`, `usrp` | a 7.2 split to an external O-RU (SR-IOV VF + `ru_mac`) or an SDR on the host |
| `radio.pf` / `radio.vf_pci` / `radio.sriov_resource` / `radio.ru_mac` | `oran` only, all required | which NIC on the node carries this fronthaul, the VF bound to DPDK, the extended resource it is exposed as, and the MAC presented to the O-RU |

`radio.pf` is what makes **two gNBs on one node** possible: they name different
PFs (or the same PF with different VFs) and nothing else has to change. The
runner refuses two radios on the same `vf_pci` or the same `ru_mac` of one node,
and warns when two of them share a PF (legal — one VF each — but worth saying).

> These four used to live on the node (`nodes.<n>.dpdk_pci`, `.sriov_resource`,
> `.ru_mac`), which is what forced one gNB per machine. The old spelling is
> still read for a node that hosts a single gNB, with a warning; naming the
> value in both places is an error.

Only `ocudu` + `monolithic` + `oran` is implemented. The others are **recognised
but refused**, with a message naming what this runner deploys:

```
gnbs[0].kind: 'oai' is recognised but not implemented yet; this runner can deploy: ocudu
```

That is the point of putting them in the schema now: a scenario can be written
against the shape before the code catches up, and an entry the runner cannot
honour fails at load time instead of coming up as an OCUDU cell that silently
ignores the file.

Adding one is additive, not a rewrite. The per-implementation naming lives in
one place — `render/gnb.PROFILES` (chart, Helm release, Deployment and NAD
names) — and the steps and the Argo catalog ask for the profile instead of
hardcoding `ocudu-gnb`. A new implementation is therefore: a renderer, a
profile entry, and the value added to the `SUPPORTED_*` tuples in
`runner/config.py`. `validate` prints the three choices per gNB so the plan
shows what would run.


### What is *not* in the file

N2/N3 addresses, the `10.0.x` access subnets, VLANs, switch ports, `/30` link
blocks, UE pools, NodePorts and namespaces' internal structure are all derived
from the **order of the gNB entries**. `runner/addressing.py` owns them; `plan`
prints the result so you can review it before anything is created.

The InfluxDB endpoint is resolved from the cluster (env `KA6G_INFLUX_*` →
`platform/ka6g-platform` ConfigMap → the running InfluxDB), never configured
here. The xApps use the in-cluster Service URL, so no node IP leaks in.

### Core placement is two fields, not one

A core is not one pod. It is a control plane (AMF, SMF, NRF, NSSF, AUSF, UDM,
UDR, PCF, MongoDB, webui) that anchors **N2**, and a UPF that anchors **N3** —
and each half takes a Multus macvlan on its own node's `cni_iface`. So placement
is stated explicitly:

```yaml
cores:
  - id: core1
    namespace: core
    control_node: ka6g-dev-wk00   # N2 anchor, required when a gNB points here
    upf_node: ka6g-dev-wk00       # N3 anchor; defaults to control_node
```

The UPF used to be pinned to the primary radio's node behind the scenes. That
made the file describe one placement while the cluster ran another, and left a
single `cni_iface` per node doing double duty. It is now a plain field, and
omitting it means "with the control plane".

With the transport network, N2 and N3 are routed through Mininet to the radio,
so keeping both halves on the core node still puts the whole core behind the
transport. Co-locating the UPF with the radio is a choice you now make (and
`plan`/`apply` will show it), not one the runner makes for you. In **direct
mode** there is no router, so a `upf_node` that is not one of the radio's nodes
only works if those nodes share one L2 domain — the config warns about that
case by name.

## NORI (the simulated radio)

`nori:` deploys the ns-3 simulator as a RAN that speaks E2 (KPM v3 / RC v3) to
the same near-RT RIC as the real gNB. It is optional, and turning it off removes
both the Deployment and the loop's steps for it.

```yaml
nori:
  enabled: true
  namespace: ran
  node: ka6g-dev-wk00
  command: ["/bin/bash"]
  args:
    - -c
    - >-
      cd /home/developer/ns-3-dev &&
      ./ns3 run nori-testbed-scenario --
      --simTime=0
```

The upstream manifest (`ran-helm-charts/nori/deployment.yaml`) is a plain
Deployment, not a chart, and it hardcodes what the runner now decides:

| Hardcoded upstream | Source of truth here |
| --- | --- |
| `--ipE2TermRic=10.233.x.y` | the RIC Service ClusterIP, resolved at render time (`ricplt/service-ricplt-e2term-sctp-alpha`) |
| `nodeSelector: ka6g-dev-wk00` | `nori.node` |
| `image: <registry>/nori` | `cluster.registry` |
| `namespace: ran` | `nori.namespace` |
| `--simTime` / which scenario | `nori.command` / `nori.args`, used verbatim |

The invocation is yours: change the scenario, the duration or the log level by
editing `args`, with no code change. The **only** thing the runner adds is the
E2 target, because a stale one is invisible — the pod starts, ns-3 runs, and the
simulator simply never attaches. Two consequences worth knowing:

* `--ipE2TermRic` / `--ipE2TermRicPort` are **rejected** in `args`: their value
  is the RIC Service ClusterIP, which is re-allocated on every RIC re-install.
* the appended flags go **last**, so they override anything the scenario text
  sets for them (ns-3's `CommandLine` keeps the last value).

The flags are appended inside the shell script when the invocation is
`["-c", "<script>"]` (otherwise they would become `$0`/`$1` of the script) and
as extra argv elements when `args` is a plain argument list.

When the E2 terminator cannot be resolved (`render` offline, before the RIC
exists) the manifest is still produced, with `--enableE2=False` and the
annotation `ka6g-testbed/e2-terminator: unresolved` — it never falls back to the
address baked into the binary.

**In the loop.** `runner apply` renders the `noriGate` argument of the
WorkflowTemplate from `nori.enabled`, so the loop cannot check a component the
config does not deploy. With it on, `verify-nori.sh` runs after the RIC (a
simulator that cannot reach E2Term is a secondary symptom of a missing RIC) and
`assert-healthy` includes it in the final verdict:

| verdict | meaning | remediated? |
| --- | --- | --- |
| `healthy` | deployed, available, E2 traffic in the log | — |
| `gate:nori-missing` | the Deployment is gone | **no** — nothing to restart; `apply` |
| `gate:nori-pod` | no available replica / a container refusing to start | yes, restart |
| `gate:nori-e2` | Running, but no E2AP traffic in the log tail | yes, restart |

A finite `--simTime` ends the ns-3 run, the container exits and restarts, which
reads as `gate:nori-e2` while it settles — use `--simTime=0` for a deployment
the loop is supposed to check.

### Host NIC preparation (commercial radio unit)

A gNB on an Open Fronthaul radio needs two NIC settings that a
`SriovNetworkNodePolicy` cannot express: the **PF ring buffers** (`ethtool -G`)
and a **per-VF MAC** with the VLAN the fronthaul is tagged with. They are
applied on the node, so they live in the node block — keyed by PF, because one
machine may carry two radios on two NICs:

```yaml
nodes:
  ka6g-dev-wk05:
    nics:
      enp23s0f1np1:                     # the PF carrying gnb1's fronthaul
        ring: { rx: 8160, tx: 8160 }
        vfs:
          - { index: 0, mac: "02:00:00:42:AC:11", vlan: 564, spoofchk: false, trust: true, mtu: 9216 }
          - { index: 1, mac: "02:00:00:42:AC:11", vlan: 0,   spoofchk: false, trust: true, mtu: 9216 }
```

The runner renders one **DaemonSet per (node, PF)**
(`nic-prep-<node>-<pf>`, in the namespace of the gNB using that NIC — or of the
first gNB on the node if none names it) and applies it in a
`nic-<node>-<pf>` step *before* the gNB. A machine with two radios on two NICs
gets two of them, each with its own `PF=` constant, so one radio's ring sizes
or VLAN can never be written onto another radio's NIC. What the pod does, and
why each part matters:

| behaviour | why |
| --- | --- |
| waits (bounded) for the PF and every declared VF | the SR-IOV operator creates the VFs asynchronously; they do not exist when the pod starts |
| compares before writing | re-running `ip link set ... vf` on a live DPDK-bound VF is not something to do on a schedule |
| re-checks every 30 s and re-applies on drift | a policy re-apply or a driver reload resets both the VF attributes and the ring sizes |
| readiness = a marker file written after convergence | so `kubectl rollout status` — and the deploy step — fail when the NIC never reached the state, instead of the gNB failing later with an untraceable vfio error |
| anything unreadable is treated as *unknown*, not as drift | a cosmetic `ip`/`ethtool` output change must not turn into a rewrite loop |

Privileges: `hostNetwork: true` (to see the host's PF) and
`privileged: true` (to write to it), nothing else — no `hostPID`, no host
filesystem mount. That is deliberate: needing the host filesystem would mean
podified `systemd`, which is worse than what this replaces.

**Do not duplicate what the operator already does.** `SriovNetworkNodePolicy`
sets `mtu`, and `spoofChk`/`trust` when it names them; `SriovNetwork` sets a
VLAN. A VF the policy already tags must stay `vlan: 0` here, or the two fight.
For the VLAN split in this testbed: OCUDU tags in software
(`vlan_tag_cp/up`), so its VF is `vlan: 0`; a gNB that expects the NIC to tag
needs `vlan: 564` here. Both on one interface is QinQ, which the radio drops.

The image is the testbed's own tooling image (`ka6g-ops`, which carries bash,
`iproute2` and `ethtool`), pulled from `cluster.registry`.

### PTP synchronisation (`nodes.<name>.nics.<iface>.ptp`)

An OCUDU cell needs the host's PHC aligned with the network's source of time
*before* the radio starts. On a free-running clock the cell comes up and carries
nothing, which reads exactly like a fronthaul fault — so this is a deploy step,
not a hand-run command:

```yaml
nodes:
  ka6g-dev-wk05:
    cni_iface: eno1
    nics:
      enp23s0f1np1:                # this NIC carries the fronthaul ...
        ring: { rx: 8160, tx: 8160 }
        vfs: [ ... ]
        ptp:                       # ... and it is the PTP port
          role: receiver           # receiver (default) | transmitter
          domain: 24               # MUST match the other end of the link
          transport: L2            # L2 | UDPv4 | UDPv6
          profile: G.8275.x        # dataset_comparison
          offset_limit_ns: 25      # receiver only: readiness is withdrawn above it
          ntp_assist: false        # seed the PHC from NTP on a cold start
```

PTP belongs to the **interface**, not the machine: each PTP-capable NIC has its
own PHC, and declaring `ptp` on a NIC block makes that interface a PTP port —
the interface name is the key, so there is no second place to keep in sync
(there used to be a free-standing `ptp_iface`, and it is now rejected with a
message pointing here).
> A block may declare only `ptp` and no ring/VF tuning: that interface then gets
> no NIC-prep DaemonSet, because there is nothing to converge on it.

#### `role: transmitter` — the node is the source of time

The default (`receiver`) assumes something upstream drives this port. When the
RU is cabled **directly** to the NIC there is nothing upstream, so the node has
to be the time source:

```yaml
        ptp:
          role: transmitter
          domain: 24               # same as the RU's PTP client
          ntp_assist: true         # or the PHC free-runs (warned at load)
          clock_class: 6           # omitted = 6; 248 is refused
```

The two words are IEEE 1588-2019's (`timeTransmitter` / `timeReceiver`) and map
one-to-one onto linuxptp's `serverOnly` / `clientOnly`. What changes, and why:

| knob | receiver | transmitter |
| --- | --- | --- |
| `serverOnly` / `clientOnly` | `0` / `0` | **`1` / `0`** — never accept an announce, always send one |
| `clockClass` | from the clock we follow | announced by us; `6` (primary reference) by default, and `248` is refused because it is the standard's *slave-only* class — a receiver is entitled to ignore an announce that carries it |
| probes | on: they watch `/var/run/ptp4l.health` + `phc2sys`'s rms | **off**: a transmitter has no `offsetFromMaster`, and the `phc2sys` container idles in `-w` (its rms watcher would restart it in a loop and the pod would never be Ready) |
| step gate | `rollout status` = offset within the limit | `rollout status` **plus** `pmc … 'GET PORT_DATA_SET'` until every interface reports `portState MASTER` |

Two honest limits of doing the transmitting role through this chart:

* **`phc2sys` stays in the receiving direction.** Its entrypoint hardcodes
  `phc2sys -s <iface> -c CLOCK_REALTIME`, so as a transmitter it does nothing at
  all (hence the probes are off). The PHC is therefore *stepped* once from NTP
  when `ntp_assist` is on and then free-runs: fine for a lab where a few ppm of
  drift is irrelevant, not a substitute for `ts2phc` + a GNSS/1PPS reference
  (`config.ts2phc.enabled` in the chart) or an external source of time.
* **`ptp_dst_mac` is not rendered.** The chart's default is the classic
  `01:1B:19:00:00:00`; G.8275.1 receivers often expect `01:80:C2:00:00:0E`. On a
  direct cable both are deliverable (no bridge drops the non-forwardable
  group), but both ends must agree — set it in the site layer
  (`ran-helm-charts/linuxptp/values.yaml`, key `config.ptp_dst_mac`) to match
  the RU.

What the runner does with either role: renders `ptp/<node>/values.yaml` and
runs a `ptp-<node>` step **between the NIC prep and the gNB** —
`helm upgrade --install` of the chart vendored with the gNB chart
(`ocudu_helm/charts/linuxptp`) into namespace `linuxptp`, over the site layer
`ran-helm-charts/linuxptp/values.yaml`, then `rollout status`. Note the values
path: the protocol knobs go **directly** under `config` (`config.domainNumber`),
which is what `templates/configmap.yml` reads; a nested `config.config.*` renders
and deploys but is silently ignored.

| decision | why |
| --- | --- |
| one release per node (`ptp-<node>`) | the chart builds one `linuxptp.cfg` per pod, and the per-node name also makes `rollout status` fail on the node that did not lock |
| only per-node/per-site knobs are rendered | probes, resources, image and `ts2phc` stay in the chart, so this does not become a second diverging copy of it |
| several PTP NICs = one release, one `-i` each | that is the chart's own model — and it means **one domain/profile/role per node** (refused at load time if two NICs disagree) and that `phc2sys` disciplines only the **first** interface's PHC (warned, receiver only) |
| the management NIC cannot be a PTP port | `cni_iface` is a typo magnet, and it would lock the wrong clock |
| `offset_limit_ns` is refused on a transmitter | it would be silently ignored: there is no upstream clock to be offset from |

Migration note: if the node still runs the hand-installed release named `ptp4l`
in `linuxptp`, remove it (`helm uninstall ptp4l -n linuxptp`) — two `ptp4l`
instances on one NIC fight over the PHC. `runner destroy` uninstalls the
runner-managed `ptp-<node>` releases, after the gNB it synchronised.

## Derived plan, per pair ordinal *i*

| What | Pair 1 (reference) | Pair 2 |
| --- | --- | --- |
| N2 block | `172.21.4.0/22` | `172.21.12.0/22` |
| N3 block | `172.21.8.0/22` | `172.21.16.0/22` |
| gNB access subnets | `10.0.2.0/24`, `10.0.3.0/24` | `10.0.4.0/24`, `10.0.5.0/24` |
| Fabric VLAN | 10 | 30 |
| Fabric link block | `192.168.1.0/24` | `192.168.2.0/24` |
| UE pools | `10.45.0.0/16`, `10.46.0.0/16` | `10.47.0.0/16`, `10.48.0.0/16` |
| NodePorts (webui/netconf) | 30002 / 30831 | 30012 / 30841 |

A core has a single UPF, so a pair always consumes exactly two /22 blocks: pair 1
takes 4 and 8, pair 2 takes 12 and 16, pair 3 takes 20 and 24. Every address,
network, VLAN and port is asserted collision-free before a command runs.

## Namespaces: one per instance

`ran`/`core` for the first pair, then `ran-2`/`core-2`, ... (set explicitly in
`testbed.yaml`). Consequences:

* NAD **names** never need a suffix — only the namespace differs, which is what
  the Open5GS chart requires anyway (`multus.*.namespace` == release namespace);
* tearing one pair down is `helm uninstall` inside one namespace, so no orphan
  NAD is left behind pointing at a stale IP;
* the cost is RBAC: every extra namespace needs a Role/RoleBinding for the Argo
  step ServiceAccount. The gates' least-privilege model is unchanged.

The reference cluster keeps its historical names (`ran`, `core`, `tp-net`) so
nothing needs migrating.

## Ownership of checks

| Check | Owner |
| --- | --- |
| Config validity, references, address collisions | `runner validate` / `preflight` |
| Nodes exist, SR-IOV resource allocatable, registry reachable, RIC present | `runner preflight` (read-only) |
| Step-to-step readiness (`helm --wait`, `kubectl rollout status`) | `runner apply` |
| 5G health verdicts and remediation | **Argo** (`ops/scripts`, the reconcile loop) |
| Reporting those verdicts | `runner status` (reads Argo; `--settle` submits one Workflow) |

The runner deliberately does **not** re-implement any health gate: that would be
a second source of truth that can drift from the one that actually remediates.

## Guarantees the code enforces

* A gNB's `core` must exist; two gNBs may not share a node (one VF / one O-RU).
* gNBs sharing a core must agree on PLMN and TAC (the AMF advertises one).
* `transport: true` on a core requires `transport.enabled`.
* Every derived address/network/VLAN/NodePort is unique; the plan is validated
  before the first command.
* The O1 datastore is patched from the chart's own XML, and a substitution that
  stops matching is an **error** — a gNB must never be deployed with the previous
  instance's identity.
* `preflight` scans all cluster NADs for duplicate static addresses, because one
  namespace per instance makes identical NAD names the easy way to collide.

## Argo with a variable number of cores and gNBs

The ops loop (`ops/`) is a single WorkflowTemplate invoked by a CronWorkflow.
Its *shape* is fixed; what varies is how many cores and radios exist. Two things
must therefore be data, not code.

### What the runner generates

| Artefact | Consumed by |
| --- | --- |
| `argo/instances.json` | the fan-out: `cores[]`, `gnbs[]`, and `stacks[]` (one entry per radio, carrying `nsCore` + `nsRan`) |
| `argo/rbac.generated.yaml` | applied by the `argo` step: Role + RoleBinding for every namespace beyond the reference set (`ran-2`, `core-2`, ...), cloned from `ops/argo/rbac.yaml` |

`stacks` is the interesting one: two radios on one core produce two entries with
the **same** `nsCore` and different `nsRan`, so a fan-out naturally runs the core
gate for the shared core and the gNB gate per radio.

RBAC is generated because it is the silent failure mode: a namespace without a
Role makes the gate answer `unknown`/`forbidden`, not "missing permission".
Cloning keeps the least-privilege rules in exactly one place.

### The fan-out shape (recommended)

Split the existing linear chain into one global chain and one per-radio chain:

```
reconcile (dag)
  ├─ ric     → check/fix/settle RIC          (once: the RIC is shared)
  ├─ stacks  → reconcile-one  × len(stacks)  (core + gNB + mininet per radio)
  ├─ influx  → check/fix/settle InfluxDB     (once)
  ├─ xapp    → check/fix/settle KPM          (once: one xApp for all radios)
  └─ ccc     → check/fix/settle CCC          (once)
```

* `reconcile-one` is a `steps` template that takes `nsCore`/`nsRan` as inputs and
  exports them as `NS_CORE`/`NS_RAN` for the gate containers. The scripts already
  read those variables (`lib.sh` defaults to `core`/`ran`), so no gate changes.
* The fan-out uses `withItems: {{workflow.parameters.stacks}}` and
  `{{item.nsCore}}` / `{{item.nsRan}}`. Keeping the list in a **parameter** rather
  than literal YAML means the same template serves every deployment; the runner
  fills it from `testbed.yaml`.
* Only the per-radio layers are fanned out. Duplicating the RIC/xApp/CCC checks
  per radio would report the same singleton fault N times and multiply the step
  pods.

### Options considered

| Option | Verdict |
| --- | --- |
| **Fan-out inside one Workflow** (`withItems` over `stacks`) | **Recommended.** One Workflow per tick whatever N is; per-radio attribution comes for free because each item is a separate node with its own verdicts |
| One CronWorkflow per instance, rendered by the runner | Simple and guaranteed to work, but N cron objects per tick, N schedules to keep in sync, and the "one reconcile loop" property is lost |
| Loop over instances in a shell step | No per-instance attribution, no per-instance retry, and re-implements Argo's fan-out in bash |

### State to be aware of

* The per-target restart budget is an annotation **on the resource**
  (`ka6g-testbed/restart-budget`), so it is already per-instance: `core`'s AMF
  and `core-2`'s AMF have independent budgets. Nothing to change.
* `verify-mininet.sh` already derives its endpoints from the NADs of
  `NS_RAN`/`NS_CORE`/`NS_TP`, so making it instance-aware is only a matter of the
  env it receives.
* A Workflow from a WorkflowTemplate does **not** inherit the template's
  `activeDeadlineSeconds`; the CronWorkflow carries its own copy. Keep both in
  sync (already documented in `ops/argo/`).

### What is implemented

`ops/argo/workflowtemplate-ops.yaml` now fans out. The entrypoint is
`reconcile-all`, a `steps` loop (sequential, not a DAG, so two stacks never
remediate the shared layers at the same time):

```
ric -> [stack]xN -> influx -> xapp -> ccc -> [assert]xN
```

| Template | Multiplicity | Content |
| --- | --- | --- |
| `chain-ric` | singleton | check/fix/settle RIC |
| `reconcile-stack` | per stack | core -> gNB -> transport (check/fix/settle) |
| `chain-influx` | singleton | check/fix/settle InfluxDB |
| `chain-xapp` | singleton | check/fix/settle KPM |
| `chain-ccc` | singleton | check/fix/settle CCC |
| `assert-stack` | per stack | the decider, once per stack |

`gate`, `wait`, `wait-short`, `remediate` and `assert-healthy` gained optional
`nsCore`/`nsRan` inputs (defaults `core`/`ran`), exported to the scripts as
`NS_CORE`/`NS_RAN`. Because the defaults are the reference values, every
pre-fan-out behaviour is unchanged.

The `stacks` argument is generated: `python -m runner render` rewrites it from
`testbed.yaml`, and the `argo` step applies the rendered WorkflowTemplate after
`install.sh`. The template keeps the reference stack as its own default, so a
plain `install.sh` still works.

Validated on the live cluster before being committed: `withParam` over a JSON
array of objects expands one node per stack with `{{item.nsCore}}` /
`{{item.nsRan}}` resolved, both as a DAG task and as a step (the sequential form
used here). `kubectl apply --dry-run=server` passes on both the source template
and the rendered one.

### Enabling the loop

`cron: true` in `testbed.yaml` applies the CronWorkflow, which carries
`dryRun: "false"` — it restarts unhealthy resources on every tick. Enable it
only after one manual Workflow has been run at `dryRun=true` and its per-stack
verdicts match the gates run by hand for each namespace.

`schedule` sets the tick. It is the ONLY part of `ops/argo/cronworkflow-reconcile.yaml`
that the runner rewrites: the cadence is site data, everything else in that file
(`concurrencyPolicy: Forbid`, the retained-history limits, `dryRun: "false"`) is
rationale that must stay readable in the cluster. The rendered CronWorkflow is
applied *after* `install.sh`, which also applies the reference file with its
`*/10` default — so the configured value is the one that survives.

Two rules, both checked (not just documented):

* **The tick must be longer than one run.** The ceiling is `argo.deadline_seconds`
  (default 540 s) and the CronWorkflow uses `concurrencyPolicy: Forbid`, so a
  shorter tick does not make the loop faster — it makes the *next* tick be
  skipped. `runner` warns at load time when the two stop being compatible, and
  when the ceiling leaves less than a minute of slack before the next sample.
* **The expression must parse.** `kubectl apply` accepts a malformed schedule
  and the CronWorkflow then simply never fires, which looks like a loop that is
  running but finds nothing. `argo.schedule` is validated at parse time (5 cron
  fields, or a descriptor from robfig/cron's set).

Measured on this cluster: a healthy pass costs **~5 minutes and up**, because it
is seven gate pods in sequence, each paying 40-90 s of scheduling and start-up,
plus `verify-gnb.sh` reading a very large OCUDU log. The NORI chain adds one
more. With the old 540 s ceiling and a 10-minute tick, passes started ending
`Step exceeded its deadline` while the testbed was healthy, so the shipped
config uses a **15-minute tick with a 780 s ceiling**. If you want faster
detection, shorten the pass (fewer sequential steps), not the margin.

## Known limitations

* **One Mininet pod serves all pairs.** Adding or removing a pair restarts it
  and interrupts every pair's data path. `apply` warns before doing so.
* Paths differ at the access edges (own hosts, ports, VLANs) but the fabric core
  (`s3`/`s4`) is shared, so paths are not link-disjoint end to end. Radios
  sharing a core also share its AMF/UPF fabric hosts; they keep one port and one
  `/30` each.
* The gNB chart ignores its `config:` block when O1 is enabled, so the DPDK VF
  in `config.hal.eal_args` is only authoritative for the non-O1 path.
* `destroy` leaves namespaces and PVCs (MongoDB data) in place.
* The ops WorkflowTemplate fans out over `stacks`, but the singleton layers
  (RIC, InfluxDB, KPM, CCC) are still checked **once**, so with several stacks
  their verdicts are asserted once per stack at the end. That is deliberate
  (one shared RIC must not be remediated twice) and costs one extra `assert`
  pod per stack.

## Layout

```
runner/
  cli.py          command line
  config.py       schema + cross-reference validation
  addressing.py   the address/link/port allocator
  render/         topology, mininet, core, gNB, xApps -> plain dicts
  observability.py InfluxDB resolution
  steps.py        ordered command plan (shared by plan/apply/destroy)
  preflight.py    read-only cluster checks
  status.py       Argo reporting
  sh.py           subprocess wrapper (dry-run aware)
tests/            pytest, including a topology regression against the reference
```

```bash
.venv/bin/python -m pytest tests/ -q
```
