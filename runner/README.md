# Scenario runner

Deploys a ka6g mobile network onto a Kubernetes cluster from a single
site-specific file. It replaces the hand-run `helm`/`kubectl` sequences in the
component READMEs with a declarative description of *what* should be running.

```
transport (optional, one) -> cores (1..n) -> gNBs (1..n) -> xApps (one set) -> rApps (one set) -> Argo (one)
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
python -m runner images                  # build/push scenario images missing from the registry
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
| `images` | **yes** | Build and push scenario-owned images only when their registry tags are missing |
| `apply` | **yes** | Preflight, render, then execute the steps |
| `status` | no | Argo workflow history and CronWorkflow state |
| `destroy` | **yes** | Reverse-order teardown of what `--config` describes (namespaces and PVCs are kept) |
| `destroy-all` | **yes** | Teardown of what is **deployed**, read from the cluster — no config file involved |

`destroy` is scoped to the config it is given: it removes the objects *that*
file describes, which is what you want while iterating on one scenario. It
stops being right the moment the file changes — a scenario switch, or any edit
to a scenario that is already applied — because the live objects were named by
the file **as it was when they were created** (a split gNB is three releases
where a monolithic one is `ocudu-gnb`, and the transport, the simulated fleets,
NORI, the CCC xApp, the slicing rApp and the O1 authorisations each exist in
some files and not others).

`destroy-all` therefore asks the **cluster** (`runner/discover.py`), not a file:

| recognised by | what it finds |
| --- | --- |
| chart family of the helm release (`CHART_FAMILIES`) | `open5gs`, `ocudu-gnb`, `ocudu-cu-cp/-cu-up/-du`, `mininet`, `onos`, `ka6g-ueransim`, `linuxptp`, the two xApp charts |
| the label `app.kubernetes.io/part-of=ka6g-testbed` | the NORI Deployment, the NIC prep DaemonSet + ConfigMap |
| name | the gNB NADs (`ocudu-gnb-n2/-n3`), which the runner applies itself |
| the rAppManager's own `/rapps` API | rApps **this repository packages** (anything else installed there is left alone) |

Argo and the O1 sweep are always emitted (both tolerate a cluster that has
neither). Steps are one per object found, in the reverse of the deploy order —
Argo first, the rApp before the xApp that consumes its policies, NORI before
the gNB it shares a namespace with, the transport last — and `--only` takes the
same per-object names (`gnb-gnb1-du`, `transport-mininet`, …). A chart the
runner starts deploying must be added to `CHART_FAMILIES`, or `destroy-all` will
not see it. Switching is then the same two commands whatever is live, and
whatever the repository files say:

    python -m runner destroy-all --yes
    python -m runner --config <the new scenario> apply --yes

Useful flags: `--config PATH`, `--out DIR`, `--only STEP` (repeatable),
`--dry-run`, `--yes`, `--skip-preflight`, `--offline` (no cluster queries).

`apply` starts with an `images` step. It checks the registry for each
scenario-owned image (the ops tooling image when needed, NORI when enabled,
each enabled xApp, and each enabled rApp) and builds/pushes only tags that are
not present. Registry
errors other than a confirmed missing manifest stop the step; they are not
treated as permission to overwrite or rebuild. Run `python -m runner images`
to perform this step separately.

## `testbed.yaml`

Only what is genuinely site specific:

| Key | Meaning |
| --- | --- |
| `cluster.registry` | Local registry the nodes pull from (`host:port`) |
| `cluster.access_ip` | Address users reach NodePorts on. Defaults to the registry host |
| `cluster.argo_node` | Node that runs the Argo step pods |
| `cluster.influx_bucket` | InfluxDB bucket the xApps write to (default `ran_metrics`). Stated, not discovered — see the note below |
| `cluster.chartmuseum_port` | ChartMuseum NodePort (default `32085`). Only read when an rApp is enabled: the rApp package names it as the artifact repository the rAppManager publishes to |
| `nodes.<name>` | Hardware facts, **once per node**: `cni_iface`, and `nics` (host NIC prep and PTP, keyed by PF — below). Radio hardware is **not** here |
| `nodes.<name>.nics.<iface>.ptp` | Makes **that interface** a PTP port: `role`, `domain`, `transport`, `profile`, `clock_class` (transmitter only), `offset_limit_ns` (receiver only), `ntp_assist`. Deployed as a `ptp-<node>` step before the gNB (below) |
| `transport.enabled` | Deploy Mininet + ONOS. `false` removes the step entirely and makes every plane direct |
| `transport.namespace` / `.node` | Where it runs |
| `transport.topology` | **Required when the transport is enabled.** The topology document the emulated network is built from: a name looked up in `topologies/` (scenario-specific) then the Mininet chart's `files/` (packaged examples), or an absolute path. Its switches are the only valid attachment points; its switches/links/hosts/QoS are kept and the scenario's gateway hosts are added to it |
| `cores[]` | `id`, `namespace`, `control_node` (AMF/SMF/NRF/… and the N2 macvlan), `upf_node` (the UPF and the N3 macvlan; defaults to `control_node`), and **`attach`** — where each half joins the emulated fabric (`{amf: s5, upf: s6}`, a single switch, or `direct`) |
| `gnbs[]` | `id`, `namespace`, `node` (monolithic) **or** `nodes` (split), **`core`** (the link), `radio`, **`attach`** (where N2/N3 enter the fabric, or `direct`), and the selectors `kind` / `split` / `radio.frontend` (see below) |
| `gnbs[].kind: ueransim` | A **simulated** fleet: `count` gNBs (ids `<id>-1` … `<id>-N`), `ues` (`count` per gNB, `podSize`), optional `traffic`. No radio hardware, no `gnb_id`/`pci`/`frontend` |
| `xapps` | `[kpm, ccc]` (order is normalised: KPM first) |
| `rapps` | rApps packaged and deployed through the Non-Rt RIC rAppManager, e.g. `[slicing]`. Empty by default (below) |
| `nori` | Optional ns-3 radio: `enabled`, `namespace` (default `ran`), `node`, `command`/`args` (the scenario invocation) |
| `argo.enabled` / `.cron` | Install the ops loop; enable the reconcile loop |
| `argo.schedule` | How often the loop runs. Cron: `"*/10 * * * *"` (default), `"0 * * * *"`, or `@hourly` / `@every 10m` |
| `argo.deadline_seconds` | Hard ceiling on ONE run (default 540). Rendered into both the WorkflowTemplate and the CronWorkflow; must stay below the tick |

`gnbs[].core` is the only wiring you *must* write. It decides the AMF address, the
NAD set and the routes, and it is what makes a gNB reach a core at all. Where
that traffic **enters the emulated network** is a second, independent choice
(`attach`, below).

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

### rApps (`rapps`)

An rApp is not a Helm release the runner applies. It is a **TOSCA CSAR** that the
Non-Rt RIC **rAppManager** onboards, primes and deploys through ONAP ACM into the
`nonrtric` namespace, on the other side of the A1 interface from the xApps. So
enabling one is one line, and the runner does what it can derive:

```yaml
rapps: [slicing]      # rapps/slicing-rapp
```

A **`rapps` step** is added after `xapps` and before `argo`: an rApp publishes A1
policies for a consumer, and the consumer here is the CCC xApp, so it must exist
first. The step runs the rApp repository's own `rappctl` — `uninstall` (failure
ignored, so a first deploy works) then `install` — rather than re-implementing
the rAppManager API here, for the same reason the xApps use `dms_cli`: the tool
owns the resume state. Three things around it are not the tool's:

| Command | Why |
| --- | --- |
| `rappctl uninstall` (failure ignored) | the normal removal path |
| **absence guard** | `rappctl uninstall` aborts the whole chain when UNDEPLOY fails, and UNDEPLOY fails on an instance a *failed* deploy left UNDEPLOYED — so the package (and the ACM instance behind it, which holds its element UUID) survives and every later install is refused. The guard deletes the instance, deprimes, deletes the package and **verifies** the 404 |
| `rappctl install` (retried) | the rAppManager primes the ACM definition asynchronously (202) and creates the instance immediately, so on a cold definition the ACM answers 400 `ServiceTemplate.state "PRIMING" INVALID`, ~1 s before the participants' `PRIME_ACK`. `rappctl` resumes from its state file, so the retry continues at the deploy |
| Deployment wait | readiness is `rollout status` on the Deployment the ACM creates (after waiting for it to exist). `rappctl install --wait` is **not** usable: it greps for a `status` field while the API answers `state` |

Three files in the package carry site data, and all three are rendered from the
config before packaging — leaving them alone is how an rApp deploys perfectly on
the machine it was written on and nowhere else:

| File | Patched from |
| --- | --- |
| chart `values.yaml` (`image.repository`) | `cluster.registry` |
| `Definitions/asd.yaml` (`target_server_uri`, artifact file) | `cluster.access_ip` + `cluster.chartmuseum_port` |
| `Files/Acm/instances/k8s-instance.json` (namespace, chart repo) | the same, plus the chart name/version read from `Chart.yaml` |
| `Files/Acm/instances/k8s-instance.json` (**element UUID**) | **derived** from the rApp id |

The element UUID matters: the ACM keys automation-composition elements by a
UUID that is unique **cluster-wide**, and rApp packages generated from the same
template carry the same constant. That is not hypothetical — every deploy of
this rApp failed with `UUID already used` because the stock `rapp-hello-world`
(deployed earlier) had claimed `d7be552e-…`. The id is therefore derived
(`uuid5` over a fixed namespace and the rApp id): stable across re-renders, and
never shared between rApps.

The chart archive name is derived from `Chart.yaml` in the same render, so
bumping the chart version cannot leave the descriptor pointing at a file that
`helm package` no longer produces.

The patch is applied to a **staged copy** under `<out>/rapps/<id>/` (with
`rappctl` copied alongside), never to the submodule. That directory is also
where `.rappctl-state` lives: it holds the instance id `install` created, and it
is what lets `destroy` undeploy the instance before deleting the package — the
rAppManager refuses to delete an rApp that still has one.

Prerequisites are **not** deployed by this runner, and `preflight` checks them
read-only: an rAppManager Service in `nonrtric` (found by the port it exposes,
see below), ChartMuseum at `cluster.access_ip:cluster.chartmuseum_port`, and the
host tools `rappctl` shells out to (`zip`, `curl`, `jq`, plus `helm`).

Once deployed, the ops loop verifies it: **`rappGate`** (rendered from `rapps`)
turns on `verify-rapp.sh`, which checks the rAppManager and PMS, the
ACM-created Deployment, and — the part nothing else covers — that the rApp's A1
loop is actually updating policies. It appears in the final assertion alongside
the other gates. See `ops/README.md`.

No `kubectl rollout status` follows the install, unlike the xApps: the ACM
creates the Helm release a moment after `install` returns, so the step waits for
the Deployment to exist and only then watches it (see the table above).

On this cluster the manager is `nonrtric/rappmanager` (NodePort 31292), **not**
the `rappmanager-exposed` name `rappctl` looks for — and `dmeparticipant` in the
same namespace also exposes port 8080. The endpoint is therefore resolved by
name family + NodePort (`preflight.resolve_rappmanager`) and passed as
`--base-url`; without it the tool would fall back to `:8080` and fail.

### gNB flavours: `kind`, `split`, `radio.frontend`

What runs in a `gnbs[]` entry is three independent choices, all defaulting to
the current deployment:

| selector | values | what it decides |
| --- | --- | --- |
| `kind` | `ocudu`, `oai` | the gNB **software**: chart, image, config-file format, Deployment name |
| `split` | `monolithic`, `cu-du` | where the CU/DU boundary is: one process, or CU-CP + CU-UP + DU as three pods placed by `nodes:` (below) |
| `radio.frontend` | `oran`, `usrp` | a 7.2 split to an external O-RU (SR-IOV VF + `ru_mac`) or an SDR on the host |
| `radio.pf` / `radio.vf_pci` / `radio.sriov_resource` / `radio.ru_mac` | `oran` only, all required | which NIC on the node carries this fronthaul, the VF bound to DPDK, the extended resource it is exposed as, and the MAC presented to the O-RU |
| `radio.dl_arfcn` / `radio.band` | optional | the cell centre as an NR-ARFCN (623334 = 3350.01 MHz in n78) and its NR band (78 = n78). Both default to the chart's value; they are written into the O1 datastore and the non-O1 config. They must agree — the runner does not derive one from the other |

`radio.pf` is what makes **two gNBs on one node** possible: they name different
PFs (or the same PF with different VFs) and nothing else has to change. The
runner refuses two radios on the same `vf_pci` or the same `ru_mac` of one node,
and warns when two of them share a PF (legal — one VF each — but worth saying).

> These four used to live on the node (`nodes.<n>.dpdk_pci`, `.sriov_resource`,
> `.ru_mac`), which is what forced one gNB per machine. The old spelling is
> still read for a node that hosts a single gNB, with a warning; naming the
> value in both places is an error.

Only `ocudu` + `oran` is implemented, in both splits (`monolithic` and
`cu-du`). The others are **recognised but refused**, with a message naming what
this runner deploys:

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


### A split gNB: `split: cu-du`

A split entry deploys the three O-RAN functions as three releases of the
upstream split charts (`ocudu-cu-cp`, `ocudu-cu-up`, `ocudu-du`), each on the
node named for it:

```yaml
gnbs:
  - id: gnb1
    namespace: ran
    core: core1
    split: cu-du
    nodes:
      cu_cp: worker-1     # N2, E1, F1-C
      cu_up: worker-3     # N3, F1-U  (or `cu: worker-1` for both halves)
      du: worker-2        # the radio: SR-IOV VF + PTP belong here
    ocudu:
      build: auto
      march: auto
      sources:
        cu_cp: {tag: release_26_10}
        cu_up: {tag: release_26_10}
        du: {tag: release_26_10}
        o1_adapter: {commit: 3d2ab11ab292ea2bb28732438a24d9675f79c6db}
        netconf: {commit: 602979a6a8be1d351bf4a2c9d709525087ab3b06}
    attach: {n2: s1, n3: s2}
    radio: {...}
```

* `nodes:` replaces `node`, and `nodes.du` is required: `radio.*` describes the
  DU's hardware, so that is the host that must have the VF and the PTP port.
  Naming both `node` and `nodes` is refused.
* `ocudu.sources` gives each function and each O1 sidecar its own git tag or
  commit in the vendored submodules (`ran-helm-charts/ocudu-gnb/vendor`); the
  registry and image names are inherited from `cluster.registry`.  A monolithic
  gNB uses `gnb` plus `o1_adapter` and `netconf` instead of `cu_cp`/`cu_up`/`du`.
* **N2/N3 move with the function that terminates them.** Both stay Multus NADs,
  but the N2 NAD is built on the CU-CP's node and the N3 NAD on the CU-UP's.
  F1-C, F1-U and E1 ride the cluster network between the charts' Services, so
  they need no addresses in the file.
* **The DU must advertise a real F1-U address.** `post-render-split.py`
  substitutes the pod IP for `f1u.ext_addr: auto`; without it the DU advertises
  `0.0.0.0`, the CU-UP drops all downlink, and the cell carries uplink only.
* **E2 is configured on all three functions** (each is a separate E2 node at the
  near-RT RIC), and **O1 runs on all three as well**. The CU halves ship no
  NETCONF server, no O1 adapter and no `values-o1.yaml`, so this is done the same
  way E2 was added to the monolithic chart: entirely in the post-renderer. It
  injects the netconf-server + o1-adapter sidecars and the init container that
  generates the config, mounts the per-function NRM datastore rendered by
  `runner/render/split.py` (`gnb/<id>/<function>-o1.xml`) and the adapter
  template overrides from `ran-helm-charts/ocudu-gnb/o1-split/`. `ocudu_helm/`
  is still untouched. Each function registers as its own node at the netconf
  server (`gnbc_001_001_<gnbid>_1`, `gnbd_001_001_<gnbid>_1`, …).
* **F1-C and E1 are headless Services.** An SCTP association dialled through a
  ClusterIP is DNAT'd to an arbitrary backend, so the DU lost F1-C (`Connection
  completed` every second, then `refused`) and the CU-UP never completed E1.
  `post-render-split.py` sets `clusterIP: None` + `publishNotReadyAddresses` on
  `<release>-cu-cp-f1c` and `<release>-e1`, so both peers dial the CU-CP pod IP.
* **The CU-CP TAI needs the site TAC.** The O1 adapter hardcodes `tac: 7` for the
  CU-CP TAI, which the AMF rejects during NG Setup
  (`misc-unknown_plmn_or_sn_pn`); the injected entrypoint substitutes the TAC
  passed in `OCUDU_SPLIT_TAC`.
* The three releases start CU-CP → CU-UP → DU (each waited for), and are removed
  in the reverse order.
* The ops loop's gNB gate is not pointed at a split gNB: `verify-gnb.sh` reads
  one Deployment and one `gnb.log`, and a split gNB has three of each. It stays
  out of the Argo `stacks` (as a simulated gNB does) instead of reporting a
  healthy gNB as failed.


### OCUDU parameters from the scenario (`ocudu.config`)

Anything the OCUDU chart does not expose as a runner key can still be set, in
OCUDU's **own config-file vocabulary**: what is written under
`gnbs[].ocudu.config` overwrites the value the runner would otherwise render.

```yaml
gnbs:
  - id: gnb1
    kind: ocudu
    ocudu:
      sources: {...}
      config:
        cell_cfg:
          nof_antennas_dl: 4
          pdsch:
            max_rank: 4
            mcs_table: qam256
          pusch:
            max_rank: 4
```

* **It is written into the O1 datastore, because that is what the gNB runs on.**
  Both shapes render with `o1.enable_ocudu_o1: true` (the chart default, and
  `render/split.py` pins it), so the chart **ignores** its `config:` YAML and the datastore
  is the config: the adapter templates it back into the gNB's own YAML at pod
  start. `runner/render/cell_overrides.py` therefore writes each leaf into the
  matching `ocudu_nrcelldu_*_extensions` container of
  `gnb/<id>/<function>-o1.xml` (monolithic: `o1Config.o1-config.xml`).
* **The mapping is the adapter's, inverted.** `cell_cfg.pdsch.max_rank` →
  `<ocudu_nrcelldu_pdsch_extensions><max_rank>`; the group table is the inverse
  of `vendor/ocudu_o1_adapter/src/yaml_to_netconf.py` (`_CHANNEL_CONTAINERS`), so
  a leaf accepted here is one the adapter knows how to render back out. Leaves
  that live in the base container (`nof_antennas_dl`, `nof_antennas_ul`,
  `common_scs`, `band`) are accepted bare; `common_scs: 30` is emitted as the
  model's `KHZ_30`. A container the chart has none of (e.g.
  `ocudu_nrcelldu_pusch_extensions`) is created.
* **Everything else fails the render**, loudly: an unknown group, a non-scalar
  leaf (lists are not projected), or a datastore with no
  `ocudu_nrcelldu_extensions` (a CU's). A silently dropped parameter would
  deploy a gNB that does not have what the scenario asked for.
* **Leaves the runner owns are refused at parse time**, with the block to use
  instead: `cell_cfg.{dl_arfcn,band,pci,plmn,tac}` come from `radio:`,
  `cell_cfg.slicing` from `radio.slices`. Only `cell_cfg:` is accepted as a
  top-level key of `config:`.
* Only the DU carries a cell, so a split gNB's CU datastores are untouched.


### Where each plane enters the emulated network (`attach`)

A gNB's traffic reaches its core either through the emulated fabric or directly
on the core's own subnet, and the two **planes** (N2/NGAP and N3/GTP-U) choose
independently. So does each half of a core (the AMF anchors N2, the UPF anchors
N3). `attach` is that choice, and it is the knob that decides which switch a
path is injected on:

```yaml
cores:
  - id: core1
    attach: {amf: s5, upf: s6}   # one entry point per plane
  gnbs:
  - id: gnb1
    attach: {n2: s1, n3: s2}
```

`attach` is **required** whenever `transport.enabled` is true: there is no
built-in fabric, so the switches come from the topology document and cannot be
guessed.

| value | meaning |
| --- | --- |
| `attach: s3` | both planes of that entry through switch `s3` |
| `attach: {n2: s3, n3: direct}` | one value per plane |
| `attach: direct` | no fabric at all: the gNB sits on the core's own `/22`s, the core half has no route to any access subnet |

With `transport.enabled: false` every `attach` is ignored (all planes direct) and
the runner warns once, so turning the emulated network off is a one-line change
that leaves the attachment plan in place. The reverse also holds: if the
transport is enabled but *nothing* attaches to it, no fabric is deployed (an
idle privileged pod is not left behind) and the warning says so.

What the runner does with it:

* **a gateway host per attachment**: an emulated host with one `origin: multus`
  interface per fabric plane (carrying the pod's default gateway) and one link
  into the fabric on the named switch. That host is what forwards between the
  pod and the emulated network, so the switch it is cabled to *is* the injection
  point;
* **`exposedNodes`**: the Mininet values name every gateway host, and the chart
  derives the Multus annotation from the topology. There is no second address
  list to drift;
* **no host, no link, no route** for a direct plane — and no VLAN, no `dev_ref`,
  no slice entry either;
* switch ports are **allocated**, not computed from an ordinal, so two gNBs on
  one switch (or N2 and N3 on one switch) cannot land on the same port. The
  first pair keeps ports 1/4/5 exactly as before;
* with `transport.topology: <file>` the document's own switches are the valid
  names; its hosts/links/QoS are kept and the generated access subnets
  (`10.0.x.0/24`) are allocated around whatever addresses it already uses.

One impossible combination is refused at load time: a gNB may not send a plane
through the fabric if the core half it talks to is `direct`. The reverse is fine
and normal — a fabric core also serves radios that bypass it.

### Simulated gNBs and UEs (`kind: ueransim`)

One entry describes a **fleet**, deployed from `ran-helm-charts/ka6g-ueransim`:

```yaml
gnbs:
  - id: sim
    namespace: sim
    node: worker-1
    core: core1
    kind: ueransim
    count: 3                        # sim-1, sim-2, sim-3
    attach: {n2: s3, n3: s7}
    radio: {plmn: "00101", tac: 1, slices: [1]}
    ues: {count: 20, podSize: 10}   # 20 UEs per gNB, 2 UE pods per gNB
```

| key | meaning |
| --- | --- |
| `count` | how many simulated gNBs this entry becomes. Always numbered (`sim-1`), even when the count is one, so growing the fleet never renames an existing gNB |
| `ues.count` | UEs **per simulated gNB** (not per entry) |
| `ues.podSize` | `nr-ue` processes per UE pod; defaults to all of the gNB's UEs |
| `traffic` | optional `enabled` / `serverAddress` / `serverPortBase` / `bitrate` / `retrySeconds` / `connectTimeoutMs`. **Off by default** — the chart's own default points at an iperf server this scenario does not deploy |
| `attach` | identical meaning to a real gNB, so a simulated fleet can be direct, emulated, or on any switch |

What is **derived**, never written:

* the gNB ids (`<entry id>-<n>`), their N2/N3 addresses and access subnets;
* the gNB and cell identity inside UERANSIM — the chart derives both from the
  entry's position in the release, so `gnb_id`, `pci`, `frontend`, `pf`,
  `vf_pci`, `sriov_resource` and `ru_mac` are **refused** on a simulated entry;
* the **IMSIs and the subscriber records**. Core *i* owns MSINs
  `100000·i` … `100000·i + UEs - 1` (core 1: `001010000100000`…), handed out per
  gNB in file order, and the core's `subscriberJob.range` is rendered from the
  same numbers with the same key/OPc the UEs are given. A simulated UE therefore
  cannot exist without a matching subscriber — the two charts' defaults are not
  relied on to agree.

A fleet is **one Helm release per (namespace, core)**, named `ueransim-<core>`:
the chart takes the AMF address, the node and the macvlan parent NIC once per
release, so everything in it must agree on them. Two nodes for one fleet, or two
different `traffic` blocks, are refused with a message saying so; use another
namespace or another core for the second node. Objects are
`<release>-gnb-<id>` / `<release>-ue-<id>`, and `nameOverride` is set to the
release name so two releases in one namespace cannot overwrite each other.

Scaling down (a smaller `count` or `ues.count`) removes the pods and shrinks the
provisioned range, but subscriber records already written stay in MongoDB — the
provisioning Job only inserts. They are inert: nothing attaches with an IMSI the
fleet no longer has.

The deployment step (`ueransim-<core>`) runs after the core and waits for every
gNB StatefulSet by name.

**In the loop.** `runner apply` renders two more WorkflowTemplate arguments from
the config, exactly as it does for NORI:

| argument | value | effect |
| --- | --- | --- |
| `simGate` | `"true"` when the config has any `kind: ueransim` entry | the `chain-sim` steps exist and run; otherwise they are skipped |
| `sims` | the fleet, one entry per release: `[{"ns","release","gnbs":[{"id","ues"}]}]` | passed as `SIM_RELEASES` to `verify-ueransim.sh` |

The runner's own catalog (`argo/instances.json`) keeps the fleet out of `stacks`:
a stack is core+gNB checked in a fixed order, while the fleet is one release with
N gNBs and its own chain. `sims` is per gNB, so two groups in one release with
different fleet sizes are still described accurately.

The chain checks three things in order — StatefulSets exist (`gate:ueransim-missing`,
needs a human), all replicas ready (`gate:ueransim-pod`, restart), and every
simulated gNB has UEs holding a PDU session, i.e. a `uesimtun*` interface
(`gate:ueransim-ues`, restart the UE StatefulSet). It sits in the loop's
**parallel** group, so a scenario with a fleet does not take any longer than one
without it. A scenario with no fleet gets `simGate: "false"` and no row at all.

**Verified on the live testbed (2026-11-23)**: release `ueransim-core1` in
namespace `sim` (2 simulated gNBs, 20 UEs) attached **`direct`** to `core1` —
`is-ngap-up: true`, SCTP association `172.21.6.97 <-> 172.21.6.94:38412`, 20
`uesimtun*` interfaces in the core's `10.45.0.0/16` pool, gate `healthy`, and the
loop repaired a killed UE pod by itself (`gate:ueransim-ues` → restart of that
one StatefulSet → `healthy`). `direct` needs the fleet on the core's own L2
(here: the same node), which is why it is the low-risk way to add a fleet: no
fabric re-render, no mininet restart.

`testbed.mixed.example.yaml` is a complete scenario with both: the real OCUDU gNB
on wk05 and a fleet on wk00, sharing core1 and the emulated transport.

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
    control_node: worker-1   # N2 anchor, required when a gNB points here
    upf_node: worker-1       # N3 anchor; defaults to control_node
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
  node: worker-1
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
| `nodeSelector: <node>` | `nori.node` |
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

## O1 (registering the gNB with the SMO)

There is no `o1:` key.  Every deployed OCUDU function is an O1 managed element,
and the runner **always** authorises it in ONAP's SDNC, so the call-home session
comes up on the first attempt instead of failing on every retry.

The endpoint is not configuration either: `infra` installs the SMO, so it is
known the same way the RIC's E2 terminator is — as a constant plus a value read
back from the cluster.

| Value | Origin |
| --- | --- |
| namespace `onap`, Service `sdnc` | constants in `runner/o1.py`, next to `RIC_NAMESPACE`/`E2TERM_SERVICE` in `runner/preflight.py` |
| RESTCONF port | `{.spec.ports[0].port}` of the `onap/sdnc` Service (`8282` only as a fallback) |
| credentials | Secret `onap-sdnc-odl-creds` (keys `login`, `password`) |
| call-home target | `sdnc-callhome.onap.svc.cluster.local:4334` — what the gNB **dials**, not the RESTCONF port |

`runner apply` inserts one `o1` step **after** the radios and before the checks,
and `destroy` prepends a matching `deregister` (with `ignore_failure`, so an
unreachable SMO cannot block a teardown).  A plan with no OCUDU radio has no
`o1` step at all, and on a cluster without the SMO the step skips itself with a
warning; `preflight` reports the same as a non-fatal `o1:sdnc` row, which keeps
"not registered" distinguishable from "never asked".

The registration is **derived from the plan**, not listed by hand: for every
non-simulated OCUDU gNB it registers one managed element — one for a monolithic
gNB, three for a CU/DU split (`<id>-cu-cp`, `<id>-cu-up`, `<id>-du`). Rename a
gNB or add a second one and the allow-list follows, because entries the plan no
longer names are **deleted** on the next registration. Only ids carrying the
`ocudu-` prefix are ever removed; anything else in SDNC belongs to another
user and is left alone. That is what keeps the list from growing forever.

### Per-function SSH host keys

ODL identifies a call-home device **by the public key it presents**, so two
functions presenting the same key are one device — the loser is dropped with
`SSH channel unexpected EOF`, which is what happened before this existed. Each
function therefore gets its own key, and three things hold that identity
together:

| Where | What |
| --- | --- |
| `<deploy>-netconf-hostkey` Secret (namespace of the gNB) | a generated RSA keypair; **created once and never rotated**, because the registration points at it |
| `runner o1 register` | the base64 body of that key, as `ssh-client-params.host-key` for the device |
| the chart's call-home script | imports the same key into the sidecar's sysrepo keystore and points the endpoint at it |

The third row is the non-obvious one. The netconf image authenticates its
call-home endpoint with a **keystore entry**, not with `/etc/ssh`; its own
script references a baked entry called `genkey`, which is identical on every
function of every gNB. Mounting a per-function key changes nothing on its own —
`post-render-split.py` also mounts a replacement `setup_callhome.sh` that
imports the function's key as `o1-hostkey` and references that. Verified on a
CU/DU split: all three functions mount as `node=<deploy>/`.

Two constraints come from ODL 5.0.7 itself, and both look like a gNB problem
from the device side:

* `CallHomeAuthProviderImpl` indexes the allow-list with
  `AuthorizedKeysDecoder.decodePublicKey(host-key)`, which wants the **base64
  body** only — an `ssh-rsa AAAA…` line cannot be parsed.
* that decoder knows only `ssh-rsa`, `ssh-dss` and `ecdsa-sha2-nistp256`. An
  **ed25519** key can never be authorised, so the Secrets are RSA.

Both failure modes are one log line apart, and neither is obvious:
`Repeating rejection of unlisted device with id of <ip>` on the SDNC side,
`SSH_MSG_DISCONNECT: 9:Server key did not validate` on the device side.

### Inspecting it

```console
runner --config testbed.yaml o1 status     # authorised vs. actually mounted
runner --config testbed.yaml o1 register --dry-run
runner --config testbed.yaml o1 deregister
```

`o1 status` reads SDNC through a `kubectl port-forward` (no NodePort, no
cluster-wide service change) and prints the difference between *what the SMO was
told* and *what is mounted*: a device in the first list and not the second is an
identity or credential problem, not a connectivity one.

### Host NIC preparation (commercial radio unit)

A gNB on an Open Fronthaul radio needs two NIC settings that a
`SriovNetworkNodePolicy` cannot express: the **PF ring buffers** (`ethtool -G`)
and a **per-VF MAC** with the VLAN the fronthaul is tagged with. They are
applied on the node, so they live in the node block — keyed by PF, because one
machine may carry two radios on two NICs:

```yaml
nodes:
  worker-2:
    nics:
      ens1f0:                     # the PF carrying gnb1's fronthaul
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
  worker-2:
    cni_iface: eno1
    nics:
      ens1f0:                # this NIC carries the fronthaul ...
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
| Simulated UE IMSIs (per core) | `00101` + `00100000`… | `00101` + `00200000`… |
| NodePorts (webui/netconf) | 30002 / 30831 | 30012 / 30841 |

IMSI blocks are per **core**, not per pair: the subscriber Job provisions one
contiguous range, so every simulated UE of a core must sit inside it. Each
additional core starts 100 000 higher, and a nonzero NodePort block is reserved
per pair only where the gNB actually has that port (a simulated gNB has no O1
NETCONF server, so it consumes none).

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

* A gNB's `core` must exist; two radios may not share a `vf_pci` or a `ru_mac`.
* A plane may only use the emulated fabric if the core half it talks to does
  (`attach` is checked in both directions: the impossible one is refused).
* An `attach` value must be a switch of the topology document
  (`transport.topology`) — there is no built-in switch list.
* `transport.topology` is required when the transport is enabled, and every
  gNB/core entry must say where it attaches (a switch, or `direct`).
* A simulated fleet stays on one node, in one release, with one `traffic` block.
* gNBs sharing a core must agree on PLMN and TAC (the AMF advertises one).
* `transport: true` on a core is refused: name the switches with `attach`.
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

### What a pass costs (measured 2026-12-01)

The gates are cheap; **step-pod start-up is the whole cost**. One pass starts 13
pods (7 singleton chains + core + 3 gNB functions + transport + assert), and the
pinned step node serialises their creation at roughly **40 s per pod**: 8 pods
took 240–285 s each, 12 took 507 s. A pass therefore lands at ~450–520 s.

Two consequences worth knowing before "optimising" the template:

* **Adding parallelism does not help; removing pods does.** Merging the stack's
  three checks into one wave made it *slower* (the same 12 pods finished at
  +507 s versus +401 s in waves of 8/3/1) because a single large burst thrashes
  containerd. The waves are kept, and the template says why.
* **The ceiling must stay below the tick.** `argo.deadline_seconds` (960) and
  `argo.schedule` (`*/20`) are rendered from the site config; a run that outlives
  its tick does not run late, it makes the next tick be skipped
  (`concurrencyPolicy: Forbid`).

`assert-healthy` re-checks **only the gates that failed** on a retry, so a
flapping gate costs one gate's time instead of the whole set. The CCC gate's
gNB-log witness follows `CCC_TARGET_PREFIX` (`gnbd_` → the DU), because on a
CU/DU split the monolithic release it used to look for does not exist.

> `kubectl apply` no longer works for these objects: the scripts ConfigMap and
> the WorkflowTemplate are past the 256 KiB `last-applied-configuration`
> annotation limit, and the apply was being rejected while `install.sh` carried
> on — the loop ran a stale template for hours. `install.sh` now replaces them,
> and after an `ops/` change you should check the LIVE object rather than the
> command's exit status.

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
| `reconcile-stack` | per stack | core -> gNB (via `chain-gnb`) -> transport |
| `chain-gnb` | per stack, `gnbGate` only | fans out one `gnb-unit` per gNB function |
| `gnb-unit` | per gNB function | check/fix/settle that one Deployment |
| `chain-influx` | singleton | check/fix/settle InfluxDB |
| `chain-xapp` | singleton | check/fix/settle KPM |
| `chain-ccc` | singleton | check/fix/settle CCC |
| `assert-stack` | per stack | the decider, once per stack |

### The gNB gate: one per function

`stacks[i].gnbFunctions` is a generated list of `"<deploy>:<role>"`, and
`chain-gnb` fans out over it. The count is data, not a mode:

| shape | list | gates |
| --- | --- | --- |
| `split: monolithic` | `["ocudu-gnb:monolithic"]` | 1 |
| `split: cu-du` | `["<gnb>-cu-cp:cu_cp", "<gnb>-cu-up:cu_up", "<gnb>-du:du"]` | 3 |

All of them run `verify-gnb-function.sh`, which reads the deployment and the role
from `GNB_FUNCTION` and judges **the planes that function initiates** plus its own
E2 agent:

| role | judged | evidence only |
| --- | --- | --- |
| `monolithic` | N2 (38412), E2 (36422) | — |
| `cu_cp` | N2, E2 | E1 38462, F1-C 38472 (listeners) |
| `cu_up` | E1 38462, E2 | — |
| `du` | F1-C 38472, E2 | — |

The listener column is the important half: when the DU cannot reach the CU-CP both
ends see a dead F1-C, but only the DU can fix it by reconnecting. A verdict on the
CU-CP would restart it and drop N2 for the whole cell.

Liveness comes from the kernel (`/proc/net/sctp/assocs`, with `ss` when the image
has it — the CU images do not), because the OCUDU log grows without bound and a
disconnect ten minutes ago leaves no trace in a bounded read.

`assert-healthy` re-runs the same list from the generated `gnbAssertions`
parameter, so the summary shows one row per function (`gnb cu_cp`, `gnb cu_up`,
`gnb du`) instead of a single `gnb` line that cannot say which one is broken.

`chain-gnb` exists as its own template because Argo resolves a step's
`steps.<name>.outputs.parameters.*` references **before** evaluating that step's
`when`: with the gNB steps inline in `reconcile-stack`, a disabled `gnbGate` made
`check` skip, and `fix`/`settle` then referenced an output that never existed —
the whole stack step failed with *"output is an absent optional"*. `chain-ccc` is
wired the same way (guarded at the entry point) for exactly this reason.

`gnbGate` is ON whenever the scenario deploys a real gNB (a simulated one is
observed through the core's counters instead), and `stacks` carries every real
radio — a split gNB no longer has to stay out of it.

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

Measured on this cluster (2026-11-23, 10 step pods, a real gNB plus a simulated
fleet): **246 s and 358 s** for a healthy pass, against **258-516 s** (median 349)
for the nine sequential passes before the change. So the pass is faster and, more
importantly, it no longer grows when a layer is added — the simulated RAN costs
nothing where NORI once added a whole chain.

The floor is set by **pod start-up, not by the checks**: a step pod pays ~85 s
before its script runs (three containers — `init`, `wait`, `main` — each taking
10-30 s to be created by containerd on `wk01`), and that cost degrades when many
pods start at once. The scripts themselves take 10-45 s each; `verify-ccc-xapp.sh`
(~110 s) and `assert-healthy` (~50-120 s, it re-runs every gate on purpose) are
the only expensive ones. Further gains have to come from *fewer pods* (one
`containerSet` step running the read-only gates inside one pod), not from more
parallelism.

## Known limitations

* **`topologies/ka6g-reference.json` is a reference, not this site's fabric.**
  The live testbed runs the `germany` document (50 switches `s0`-`s49`) as
  `topologies/ka6g-germany-fabric.json`, which is that fabric with its hosts
  removed — the seven hosts the chart's own document carries (`gnb0`-`gnb4`,
  `gnbphy`, `core`) are replaced by the gateway hosts the runner generates from
  the attachment plan. Naming a document that still has hosts re-adds them on
  top of the runner's own and changes every path. `attach` points are only valid
  against the document you point at, and applying a topology derived from the
  wrong one replaces the whole fabric — restarting the shared mininet pod and
  cutting every path, the real gNB's included. Check the switch names before an
  `apply` that touches the transport.
* **One Mininet pod serves all pairs.** Adding or removing a pair restarts it
  and interrupts every pair's data path. `apply` warns before doing so.
* Paths differ at the access edges (own gateway hosts, ports, VLANs) but the
  fabric core (`s3`/`s4`) is shared, so paths are not link-disjoint end to end.
  Radios sharing a core also share its AMF/UPF fabric hosts; they keep one port
  and one `/30` each.
* A scenario whose **only** radio is simulated has no `stack` for that core: the
  fan-out (`stacks`) is built from real gNBs, so the core's own gates run only as
  part of another stack. The fleet itself is gated (`simGate`, see above), and
  its `uesimtun` check fails loudly when the core side is the problem.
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
  addressing.py   the address/link/port/IMSI allocator
  fabric.py       resolves and reads the topology document (transport.topology)
  render/         topology, mininet, core, gNB, ueransim, xApps, rApps -> plain dicts
  observability.py InfluxDB resolution
  steps.py        ordered command plan (shared by plan/apply/destroy)
  preflight.py    read-only cluster checks
  status.py       Argo reporting
  sh.py           subprocess wrapper (dry-run aware)
topologies/       scenario fabrics (ka6g-reference.json = the live seven switches)
tests/            pytest, including the reference topology guard (tests/data/)
```

```bash
.venv/bin/python -m pytest tests/ -q
```
