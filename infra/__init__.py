"""Platform installer for the ka6g testbed.

The scenario deployer (:mod:`runner`) assumes a cluster already exists: it needs
a kubeconfig, a registry to pull images from, a ChartMuseum for the RIC charts,
InfluxDB for the xApp metrics, and the RICs themselves.  This package builds
that platform from bare Ubuntu machines:

    machines -> kubespray cluster -> storage -> registry -> chartmuseum
             -> MCP server -> influxdb -> near-RT RIC -> non-RT RIC
             -> NVIDIA GPU operator -> vLLM

Two properties are structural, not incidental:

* **One description per cluster.**  `infra/clusters/<name>.yaml` is the only
  file a human edits.  The kubespray inventory under `k8s/inventory/<name>/` is
  *generated* from it, so the existing `ka6g-cluster` inventory can be
  regenerated and the running cluster is therefore reproducible from a config.
* **The installer only ever talks to the cluster it created.**  Every kubectl
  and helm command runs with `KUBECONFIG` and the `HELM_*` repository/cache
  paths redirected into `infra/generated/<name>/`, and `apply` refuses a
  kubeconfig that is not the one it fetched itself.  A config marked
  `protected: true` (the live cluster) is refused outright.

Pipeline: `config.load()` -> `render.render_all()` -> `steps.build_install()`
-> `steps.execute()`.  Only `render.write()` writes files; only
`sh.Runner.run()` executes commands.
"""

__version__ = "0.1.0"
