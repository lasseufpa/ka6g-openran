"""The cluster description: ``infra/clusters/<name>.yaml``.

One file per cluster, and it is the only file a human edits.  Everything the
kubespray inventory, the addon manifests and the Helm values contain is derived
from it, so the running cluster is reproducible from a config rather than from
a directory of hand-maintained YAML.

Structure, and why it is shaped this way:

* ``nodes`` is a **mapping**, because the key is the inventory hostname, which
  kubespray turns into the Kubernetes node name (``kube_override_hostname``).
  Instances therefore reference a node by name, never by IP, and a node is
  described once.
* Every component takes ``nodes: [..]`` -- a **list**.  Upstream charts for the
  RICs expose no nodeSelector at all, so placement is enforced with a label
  (``ka6g.io/<component>=true``) that the installer puts on exactly those
  nodes; a list keeps that expressible for a component spread over several
  machines.
* Validation has two regimes, copied from ``runner/config.py``: per-value
  parsing fails fast, cross-section checks collect every error and raise once.

Nothing here reads the cluster.  ``kube_version`` is checked against the pinned
kubespray's own checksum table (a local file), which is what stops a submodule
bump from silently changing the cluster.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

from .errors import ConfigError

REPO = Path(__file__).resolve().parents[1]

TOP_LEVEL_KEYS = {"cluster", "ssh", "nodes", "kubernetes", "components"}
CLUSTER_KEYS = {
    "name",
    "kube_version",
    "api_address",
    "protected",
    "inventory_dir",
    "registry",
}
REGISTRY_KEYS = {"node_port", "storage_class", "size", "images"}
SSH_KEYS = {"user", "password", "private_key", "become_password", "port"}
NODE_KEYS = {"address", "roles", "gpu", "cni_iface", "node_labels"}
KUBERNETES_KEYS = {
    "network_plugin",
    "service_cidr",
    "pod_cidr",
    "ovn_iface",
    "anonymous_auth",
    "sysctl",
}
COMPONENT_KEYS = {
    "chartmuseum",
    "mcp_server",
    "influxdb",
    "grafana",
    "near_rt_ric",
    "non_rt_ric",
    "gpu_operator",
    "vllm",
}

#: Node roles, keyed to the kubespray inventory groups they feed.
ROLES = ("control_plane", "etcd", "worker")

#: The kubespray pin's own list of downloadable Kubernetes versions.  Used to
#: reject a typo or a version this submodule cannot install.
CHECKSUMS = (
    REPO
    / "k8s"
    / "kubespray"
    / "roles"
    / "kubespray_defaults"
    / "vars"
    / "main"
    / "checksums.yml"
)

#: NodePorts must sit in the default range or the API server rejects them at
#: apply time -- long after the install has printed "configured".
NODEPORT_RANGE = range(30000, 32768)

#: Nodes are named after Kubernetes objects, so a DNS label is the right shape.
DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")

#: Kubernetes quantity, as accepted by a PVC or a resource request.
QUANTITY = re.compile(r"^\d+(Ki|Mi|Gi|Ti)?$")

#: Label keys the installer writes on nodes.  Kept here so the renderers, the
#: placement step and the doctor all agree on the spelling.
LABEL_PREFIX = "ka6g.io/"


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Registry:
    """The in-cluster registry kubespray deploys (replaces ``docker_registry/``)."""

    node_port: int = 32000
    storage_class: str = "local-path"
    size: str = "50Gi"
    #: Images already present on the local docker daemon that the registry has to
    #: serve, e.g. a hand-built ``ueransim-local:traffic-v1``.  ``apply`` tags each
    #: one with this registry's endpoint and pushes it, so a freshly built cluster
    #: can run a scenario without anyone touching a shell.  The destination keeps
    #: only the last path component of the source, i.e. ``<endpoint>/<name>:<tag>``.
    images: tuple[str, ...] = ()


@dataclass(frozen=True)
class Cluster:
    name: str
    kube_version: str
    api_address: str
    protected: bool = False
    inventory_dir: Path = REPO / "k8s" / "inventory"
    registry: Registry = field(default_factory=Registry)


@dataclass(frozen=True)
class Ssh:
    user: str
    password: str | None = None
    private_key: str | None = None
    become_password: str | None = None
    port: int = 22


@dataclass(frozen=True)
class Node:
    name: str
    address: str
    roles: tuple[str, ...] = ("worker",)
    gpu: bool = False
    cni_iface: str = "ens18"
    labels: Mapping[str, str] = field(default_factory=dict)

    def has(self, role: str) -> bool:
        return role in self.roles


@dataclass(frozen=True)
class Kubernetes:
    network_plugin: str = "kube-ovn"
    service_cidr: str = "10.233.0.0/18"
    pod_cidr: str = "10.233.64.0/18"
    ovn_iface: str = "ens18,enp6s18,enp1s0,eno1"
    #: Always true; see :func:`_anonymous_auth` for why it is not optional.
    anonymous_auth: bool = True
    sysctl: Mapping[str, Any] = field(
        default_factory=lambda: {"fs.inotify.max_user_instances": 1024}
    )


@dataclass(frozen=True)
class Placement:
    """Where a component is allowed to run.

    ``nodes`` empty means "let the scheduler decide" -- legal, but it makes the
    install non-reproducible, so the loader warns.
    """

    enabled: bool = False
    nodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Chartmuseum(Placement):
    node_port: int = 32085
    size: str = "8Gi"


@dataclass(frozen=True)
class McpServer(Placement):
    node_port: int | None = None
    chart_version: str | None = None


@dataclass(frozen=True)
class InfluxDb(Placement):
    node_port: int = 32086
    org: str = "lasse"
    admin_user: str = "admin"
    admin_password: str = "password"
    token: str = "influxdbtoken"
    buckets: tuple[str, ...] = ("ran_metrics", "devices_ports")
    retention: str = "48h"
    size: str = "10Gi"


@dataclass(frozen=True)
class Grafana(Placement):
    node_port: int = 31000


@dataclass(frozen=True)
class NearRtRic(Placement):
    pass


@dataclass(frozen=True)
class NonRtRic(Placement):
    pass


@dataclass(frozen=True)
class GpuOperator:
    enabled: bool = False
    version: str | None = None


@dataclass(frozen=True)
class Vllm:
    """One vLLM serving instance.

    The chart hardcodes its Deployment selector to ``environment: test`` /
    ``release: test``, so two releases in one namespace fight over each other's
    pods.  Each instance therefore gets its own namespace, which is why
    ``namespace`` is derived and not configurable.
    """

    name: str
    nodes: tuple[str, ...]
    replicas: int = 1
    model_id: str = "Qwen/Qwen3-14B"
    served_model_name: str | None = None
    quantization: str | None = None
    max_model_len: int | None = None
    #: ``nvidia.com/gpu.product`` of the target node.  Optional: read from the
    #: live node at apply time, because the GPU operator sets it and the value
    #: cannot be known before the operator has run.
    gpu_model: str | None = None
    storage: str = "70Gi"
    service_port: int = 8000
    node_port: int | None = None
    hf_token: str | None = None

    @property
    def namespace(self) -> str:
        return f"vllm-{self.name}"

    @property
    def label(self) -> str:
        return f"{LABEL_PREFIX}vllm-{self.name}"


@dataclass(frozen=True)
class Components:
    chartmuseum: Chartmuseum = field(default_factory=Chartmuseum)
    mcp_server: McpServer = field(default_factory=McpServer)
    influxdb: InfluxDb = field(default_factory=InfluxDb)
    grafana: Grafana = field(default_factory=Grafana)
    near_rt_ric: NearRtRic = field(default_factory=NearRtRic)
    non_rt_ric: NonRtRic = field(default_factory=NonRtRic)
    gpu_operator: GpuOperator = field(default_factory=GpuOperator)
    vllm: tuple[Vllm, ...] = ()

    def placements(self) -> list[tuple[str, Placement]]:
        """Every named component that has a ``nodes`` list, in install order."""
        return [
            ("chartmuseum", self.chartmuseum),
            ("mcp_server", self.mcp_server),
            ("influxdb", self.influxdb),
            ("grafana", self.grafana),
            ("near_rt_ric", self.near_rt_ric),
            ("non_rt_ric", self.non_rt_ric),
        ]

    @property
    def enabled_names(self) -> tuple[str, ...]:
        names = [name for name, comp in self.placements() if comp.enabled]
        names.extend(instance.name for instance in self.vllm)
        if self.gpu_operator.enabled:
            names.append("gpu_operator")
        return tuple(names)


@dataclass(frozen=True)
class Infra:
    """A parsed and validated cluster description."""

    cluster: Cluster
    ssh: Ssh
    nodes: Mapping[str, Node]
    kubernetes: Kubernetes
    components: Components
    warnings: tuple[str, ...] = ()
    source: Path | None = None

    # -- derived views ----------------------------------------------------- #

    @property
    def control_plane(self) -> Node:
        for node in self.nodes.values():
            if node.has("control_plane"):
                return node
        raise ConfigError("no node declares the control_plane role")  # pragma: no cover

    @property
    def etcd_nodes(self) -> tuple[Node, ...]:
        return tuple(n for n in self.nodes.values() if n.has("etcd"))

    @property
    def workers(self) -> tuple[Node, ...]:
        return tuple(n for n in self.nodes.values() if n.has("worker"))

    @property
    def gpu_nodes(self) -> tuple[Node, ...]:
        return tuple(n for n in self.nodes.values() if n.gpu)

    def node(self, name: str) -> Node:
        try:
            return self.nodes[name]
        except KeyError as exc:  # pragma: no cover - validated already
            raise ConfigError(f"unknown node {name!r}") from exc

    @property
    def enabled(self) -> tuple[str, ...]:
        return self.components.enabled_names

    @property
    def registry_endpoint(self) -> str:
        return f"{self.cluster.api_address}:{self.cluster.registry.node_port}"

    @property
    def chartmuseum_endpoint(self) -> str:
        return f"http://{self.cluster.api_address}:{self.components.chartmuseum.node_port}"

    def placement_label(self, component: str) -> str:
        return f"{LABEL_PREFIX}{component.replace('_', '-')}"


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #


def load(path: str | Path) -> Infra:
    """Read and validate a cluster description."""
    source = Path(path).expanduser()
    if not source.exists():
        raise ConfigError(
            f"{source}: not found. Copy one of infra/clusters/*.yaml and edit it "
            "(ka6g-lab.yaml provisions bare VMs; ka6g-live.yaml describes the "
            "running cluster and is protected)."
        )
    try:
        raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{source}: invalid YAML: {exc}") from exc
    return parse(raw, source=source)


def parse(raw: Any, source: Path | None = None) -> Infra:
    """Validate an already-loaded document (used by the tests)."""
    data = _require_mapping(raw, "config")
    _reject_unknown(data, TOP_LEVEL_KEYS, "config")

    nodes = _parse_nodes(_require(data, "nodes", "config"))
    ssh = _parse_ssh(_require(data, "ssh", "config"))
    kubernetes = _parse_kubernetes(data.get("kubernetes") or {})
    cluster = _parse_cluster(_require(data, "cluster", "config"), nodes)
    components = _parse_components(data.get("components") or {})

    errors, warnings = _validate(cluster, ssh, nodes, kubernetes, components)
    if errors:
        where = f" ({source})" if source else ""
        raise ConfigError(
            f"invalid cluster description{where}:\n  - " + "\n  - ".join(errors)
        )

    return Infra(
        cluster=cluster,
        ssh=ssh,
        nodes=nodes,
        kubernetes=kubernetes,
        components=components,
        warnings=tuple(warnings),
        source=source,
    )


# --------------------------------------------------------------------------- #
# Section parsers
# --------------------------------------------------------------------------- #


def _parse_cluster(raw: Any, nodes: Mapping[str, Node]) -> Cluster:
    data = _require_mapping(raw, "cluster")
    _reject_unknown(data, CLUSTER_KEYS, "cluster")

    name = _as_str(_require(data, "name", "cluster"), "cluster.name")
    if len(name) > 63 or not DNS_LABEL.match(name):
        raise ConfigError(
            f"cluster.name: {name!r} is not a DNS label (lowercase alphanumerics "
            "and '-', at most 63 characters). It is used as the kubeconfig "
            "context, the generated directory name and the inventory directory."
        )

    # Pinned on purpose: kubespray's default is "first key of the checksum
    # table", so a submodule update would silently change the cluster version.
    kube_version = _as_str(
        _require(data, "kube_version", "cluster"), "cluster.kube_version"
    )

    control_planes = [n for n in nodes.values() if n.has("control_plane")]
    default_api = control_planes[0].address if control_planes else None
    if data.get("api_address") is None and default_api is None:
        raise ConfigError(
            "cluster.api_address: required because no node declares the "
            "control_plane role"
        )
    api_address = _as_ipv4(
        _as_str(data.get("api_address") or default_api, "cluster.api_address"),
        "cluster.api_address",
    )

    inventory_raw = data.get("inventory_dir")
    if inventory_raw is None:
        inventory_dir = REPO / "k8s" / "inventory" / name
    else:
        inventory_dir = Path(_as_str(inventory_raw, "cluster.inventory_dir")).expanduser()
        if not inventory_dir.is_absolute():
            inventory_dir = REPO / inventory_dir

    return Cluster(
        name=name,
        kube_version=kube_version,
        api_address=api_address,
        protected=_as_bool(data.get("protected", False), "cluster.protected"),
        inventory_dir=inventory_dir,
        registry=_parse_registry(data.get("registry") or {}),
    )


def _parse_registry(raw: Any) -> Registry:
    data = _require_mapping(raw, "cluster.registry")
    _reject_unknown(data, REGISTRY_KEYS, "cluster.registry")
    return Registry(
        node_port=_as_node_port(
            data.get("node_port", 32000), "cluster.registry.node_port"
        ),
        storage_class=_as_str(
            data.get("storage_class", "local-path"), "cluster.registry.storage_class"
        ),
        size=_as_quantity(data.get("size", "50Gi"), "cluster.registry.size"),
        images=_as_str_list(
            data.get("images") or [], "cluster.registry.images"
        ),
    )


def _parse_ssh(raw: Any) -> Ssh:
    data = _require_mapping(raw, "ssh")
    _reject_unknown(data, SSH_KEYS, "ssh")

    user = _as_str(_require(data, "user", "ssh"), "ssh.user")
    password = _optional_str(data.get("password"), "ssh.password")
    private_key = _optional_str(data.get("private_key"), "ssh.private_key")
    if password and private_key:
        raise ConfigError(
            "ssh: set either password or private_key, not both (kubespray would "
            "prefer the key and the password would look silently ignored)"
        )
    become = data.get("become_password") or password
    return Ssh(
        user=user,
        password=password,
        private_key=private_key,
        become_password=_optional_str(become, "ssh.become_password"),
        port=_as_int(data.get("port", 22), "ssh.port"),
    )


def _parse_nodes(raw: Any) -> dict[str, Node]:
    data = _require_mapping(raw, "nodes")
    if not data:
        raise ConfigError("nodes: at least one node is required")

    nodes: dict[str, Node] = {}
    for name, body in data.items():
        where = f"nodes.{name}"
        if not isinstance(name, str) or not DNS_LABEL.match(name) or len(name) > 63:
            raise ConfigError(
                f"{where}: the node name is the inventory hostname and becomes the "
                "Kubernetes node name, so it must be a DNS label"
            )
        body = _require_mapping(body, where)
        _reject_unknown(body, NODE_KEYS, where)

        address = _as_ipv4(_as_str(_require(body, "address", where), f"{where}.address"), f"{where}.address")

        roles_raw = body.get("roles")
        if roles_raw is None:
            roles = ("worker",)
        else:
            if not isinstance(roles_raw, list) or not roles_raw:
                raise ConfigError(f"{where}.roles: expected a non-empty list of {ROLES}")
            roles = []
            for item in roles_raw:
                role = _as_str(item, f"{where}.roles")
                if role not in ROLES:
                    raise ConfigError(
                        f"{where}.roles: {role!r} is not a role. Use any of {', '.join(ROLES)}."
                    )
                if role not in roles:
                    roles.append(role)
            roles = tuple(roles)

        nodes[name] = Node(
            name=name,
            address=address,
            roles=roles,
            gpu=_as_bool(body.get("gpu", False), f"{where}.gpu"),
            cni_iface=_as_str(body.get("cni_iface", "ens18"), f"{where}.cni_iface"),
            labels=_parse_labels(body.get("node_labels") or {}, f"{where}.node_labels"),
        )
    return nodes


def _parse_kubernetes(raw: Any) -> Kubernetes:
    data = _require_mapping(raw, "kubernetes")
    _reject_unknown(data, KUBERNETES_KEYS, "kubernetes")

    plugin = _as_str(data.get("network_plugin", "kube-ovn"), "kubernetes.network_plugin")
    if plugin != "kube-ovn":
        raise ConfigError(
            f"kubernetes.network_plugin: {plugin!r} is not supported. This installer "
            "renders Kube-OVN settings (Multus, geneve, ipvs); add a renderer before "
            "enabling another CNI."
        )

    sysctl_raw = data.get("sysctl") or {"fs.inotify.max_user_instances": 1024}
    sysctl = _require_mapping(sysctl_raw, "kubernetes.sysctl")
    for key, value in sysctl.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError("kubernetes.sysctl: keys must be sysctl names")
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ConfigError(
                f"kubernetes.sysctl.{key}: expected an integer or a string, got {value!r}"
            )

    return Kubernetes(
        network_plugin=plugin,
        service_cidr=_as_cidr(data.get("service_cidr", "10.233.0.0/18"), "kubernetes.service_cidr"),
        pod_cidr=_as_cidr(data.get("pod_cidr", "10.233.64.0/18"), "kubernetes.pod_cidr"),
        ovn_iface=_as_str(
            data.get("ovn_iface", "ens18,enp6s18,enp1s0,eno1"), "kubernetes.ovn_iface"
        ),
        anonymous_auth=_anonymous_auth(data.get("anonymous_auth", True)),
        sysctl=dict(sysctl),
    )


def _anonymous_auth(value: Any) -> bool:
    """`anonymous-auth` on kube-apiserver.  Only `true` is installable.

    Not a style choice: kubespray waits for the control plane with an
    unauthenticated `GET /healthz` and requires status 200
    (roles/kubernetes/control-plane/handlers/main.yml:107; the same probe is used
    by node-label, ansible, cluster_roles and preinstall).  With
    `--anonymous-auth=false` every one of those returns 401, and `cluster.yml`
    fails *after* the API server is already up -- which is exactly what happened
    when this was tried on a lab cluster (60 retries, then "Status code was -1").

    Authorization is still entirely RBAC, so enabling anonymous authentication
    exposes only the default `system:public-info-viewer` endpoints
    (/healthz, /livez, /readyz, /version); see k8s/kubespray/docs/operations/
    hardening.md:122.
    """
    enabled = _as_bool(value, "kubernetes.anonymous_auth")
    if not enabled:
        raise ConfigError(
            "kubernetes.anonymous_auth: must be true. kubespray's control-plane "
            "handlers wait for an unauthenticated GET /healthz returning 200 "
            "(roles/kubernetes/control-plane/handlers/main.yml); with "
            "`anonymous-auth: false` that is 401 and cluster.yml fails after the "
            "API server is already running. Access is still decided by RBAC, so "
            "this only exposes /healthz, /livez, /readyz and /version."
        )
    return True


def _parse_components(raw: Any) -> Components:
    data = _require_mapping(raw, "components")
    _reject_unknown(data, COMPONENT_KEYS, "components")

    chartmuseum_enabled, chartmuseum_nodes, body = _placement(
        data.get("chartmuseum") or {}, "components.chartmuseum", {"node_port", "size"}
    )
    chartmuseum = Chartmuseum(
        enabled=chartmuseum_enabled,
        nodes=chartmuseum_nodes,
        node_port=_as_node_port(
            body.get("node_port", 32085), "components.chartmuseum.node_port"
        ),
        size=_as_quantity(body.get("size", "8Gi"), "components.chartmuseum.size"),
    )

    mcp_enabled, mcp_nodes, body = _placement(
        data.get("mcp_server") or {}, "components.mcp_server", {"node_port", "chart_version"}
    )
    mcp_server = McpServer(
        enabled=mcp_enabled,
        nodes=mcp_nodes,
        node_port=(
            None
            if body.get("node_port") is None
            else _as_node_port(body["node_port"], "components.mcp_server.node_port")
        ),
        chart_version=_optional_str(body.get("chart_version"), "components.mcp_server.chart_version"),
    )

    influx_enabled, influx_nodes, body = _placement(
        data.get("influxdb") or {},
        "components.influxdb",
        {"node_port", "org", "admin_user", "admin_password", "token", "buckets", "retention", "size"},
    )
    influxdb = InfluxDb(
        enabled=influx_enabled,
        nodes=influx_nodes,
        node_port=_as_node_port(body.get("node_port", 32086), "components.influxdb.node_port"),
        org=_as_str(body.get("org", "lasse"), "components.influxdb.org"),
        admin_user=_as_str(body.get("admin_user", "admin"), "components.influxdb.admin_user"),
        admin_password=_as_str(
            body.get("admin_password", "password"), "components.influxdb.admin_password"
        ),
        token=_as_str(body.get("token", "influxdbtoken"), "components.influxdb.token"),
        buckets=_as_str_list(
            body.get("buckets") or ["ran_metrics", "devices_ports"],
            "components.influxdb.buckets",
        ),
        retention=_as_str(
            body.get("retention", "48h"),
            "components.influxdb.retention",
        ),
        size=_as_quantity(body.get("size", "10Gi"), "components.influxdb.size"),
    )

    grafana_enabled, grafana_nodes, body = _placement(
        data.get("grafana") or {}, "components.grafana", {"node_port"}
    )
    grafana = Grafana(
        enabled=grafana_enabled,
        nodes=grafana_nodes,
        node_port=_as_node_port(
            body.get("node_port", 31000), "components.grafana.node_port"
        ),
    )

    near_enabled, near_nodes, _ = _placement(
        data.get("near_rt_ric") or {}, "components.near_rt_ric", set()
    )
    near_rt_ric = NearRtRic(enabled=near_enabled, nodes=near_nodes)

    nonrt_enabled, nonrt_nodes, _ = _placement(
        data.get("non_rt_ric") or {}, "components.non_rt_ric", set()
    )
    non_rt_ric = NonRtRic(enabled=nonrt_enabled, nodes=nonrt_nodes)

    vllm = _parse_vllm(data.get("vllm") or [])

    gpu_raw = data.get("gpu_operator")
    if gpu_raw is None:
        # Enabling vLLM implies the operator: the chart needs the `nvidia`
        # RuntimeClass and the nvidia.com/gpu resource, and neither exists
        # without it.
        gpu_operator = GpuOperator(enabled=bool(vllm))
    else:
        gpu_body = _require_mapping(gpu_raw, "components.gpu_operator")
        _reject_unknown(gpu_body, {"enabled", "version"}, "components.gpu_operator")
        gpu_operator = GpuOperator(
            enabled=_as_bool(
                gpu_body.get("enabled", bool(vllm)), "components.gpu_operator.enabled"
            ),
            version=_optional_str(gpu_body.get("version"), "components.gpu_operator.version"),
        )

    return Components(
        chartmuseum=chartmuseum,
        mcp_server=mcp_server,
        influxdb=influxdb,
        grafana=grafana,
        near_rt_ric=near_rt_ric,
        non_rt_ric=non_rt_ric,
        gpu_operator=gpu_operator,
        vllm=tuple(vllm),
    )


def _parse_vllm(raw: Any) -> list[Vllm]:
    if not isinstance(raw, list):
        raise ConfigError("components.vllm: expected a list of instances")

    instances: list[Vllm] = []
    for index, item in enumerate(raw):
        where = f"components.vllm[{index}]"
        body = _require_mapping(item, where)
        _reject_unknown(
            body,
            {
                "name",
                "nodes",
                "replicas",
                "model_id",
                "served_model_name",
                "quantization",
                "max_model_len",
                "gpu_model",
                "storage",
                "service_port",
                "node_port",
                "hf_token",
            },
            where,
        )

        name = _as_str(_require(body, "name", where), f"{where}.name")
        if not DNS_LABEL.match(name):
            raise ConfigError(f"{where}.name: {name!r} is not a DNS label")

        instances.append(
            Vllm(
                name=name,
                nodes=_as_str_list(_require(body, "nodes", where), f"{where}.nodes"),
                replicas=_as_int(body.get("replicas", 1), f"{where}.replicas"),
                model_id=_as_str(body.get("model_id", "Qwen/Qwen3-14B"), f"{where}.model_id"),
                served_model_name=_optional_str(
                    body.get("served_model_name"), f"{where}.served_model_name"
                ),
                quantization=_optional_str(
                    body.get("quantization"), f"{where}.quantization"
                ),
                max_model_len=(
                    None
                    if body.get("max_model_len") is None
                    else _as_int(body["max_model_len"], f"{where}.max_model_len")
                ),
                gpu_model=_optional_str(body.get("gpu_model"), f"{where}.gpu_model"),
                storage=_as_quantity(body.get("storage", "70Gi"), f"{where}.storage"),
                service_port=_as_int(body.get("service_port", 8000), f"{where}.service_port"),
                node_port=(
                    None
                    if body.get("node_port") is None
                    else _as_node_port(body["node_port"], f"{where}.node_port")
                ),
                hf_token=_optional_str(body.get("hf_token"), f"{where}.hf_token"),
            )
        )
    return instances


def _placement(
    raw: Any, where: str, extra_keys: set[str]
) -> tuple[bool, tuple[str, ...], Mapping[str, Any]]:
    data = _require_mapping(raw, where)
    _reject_unknown(data, {"enabled", "nodes"} | extra_keys, where)
    return (
        _as_bool(data.get("enabled", False), f"{where}.enabled"),
        _as_str_list(data.get("nodes") or [], f"{where}.nodes"),
        data,
    )


# --------------------------------------------------------------------------- #
# Cross-section validation
# --------------------------------------------------------------------------- #


def _validate(
    cluster: Cluster,
    ssh: Ssh,
    nodes: Mapping[str, Node],
    kubernetes: Kubernetes,
    components: Components,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    control_planes = [n for n in nodes.values() if n.has("control_plane")]
    if len(control_planes) != 1:
        names = ", ".join(n.name for n in control_planes) or "none"
        errors.append(
            "nodes: exactly one node must declare the control_plane role "
            f"(found {len(control_planes)}: {names})"
        )
    if not any(n.has("etcd") for n in nodes.values()):
        errors.append("nodes: at least one node must declare the etcd role")
    if not any(n.has("worker") for n in nodes.values()):
        errors.append(
            "nodes: at least one node must declare the worker role -- kubespray "
            "does not taint the control plane, but a cluster with no worker has "
            "nowhere to schedule components"
        )

    # -- placement references --------------------------------------------- #
    for name, comp in components.placements():
        if not comp.enabled:
            continue
        _check_nodes(comp.nodes, nodes, f"components.{name}.nodes", errors)
        if not comp.nodes:
            warnings.append(
                f"components.{name}: enabled with no nodes, so the scheduler "
                "decides where it runs (set components.%s.nodes to pin it)" % name
            )
    for instance in components.vllm:
        _check_nodes(
            instance.nodes, nodes, f"components.vllm[{instance.name}].nodes", errors
        )
        if not instance.nodes:
            errors.append(
                f"components.vllm[{instance.name}].nodes: at least one GPU node is "
                "required (a served model must run somewhere)"
            )
        for node_name in instance.nodes:
            node = nodes.get(node_name)
            if node is not None and not node.gpu:
                errors.append(
                    f"components.vllm[{instance.name}].nodes: {node_name} is not "
                    "marked gpu: true"
                )

    names = [i.name for i in components.vllm]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    for dup in duplicates:
        errors.append(f"components.vllm: duplicate instance name {dup!r}")

    # -- dependencies ------------------------------------------------------ #
    rics = [
        name
        for name, comp in (
            ("near_rt_ric", components.near_rt_ric),
            ("non_rt_ric", components.non_rt_ric),
        )
        if comp.enabled
    ]
    if rics and not components.chartmuseum.enabled:
        errors.append(
            f"components.{rics[0]}: requires components.chartmuseum -- the RIC "
            "charts are pulled from a local ChartMuseum (ric-common for the "
            "near-RT RIC, Strimzi for the non-RT RIC)"
        )
    if components.vllm and not components.gpu_operator.enabled:
        errors.append(
            "components.gpu_operator.enabled: must be true when components.vllm is "
            "not empty (the vLLM chart needs the nvidia RuntimeClass and the "
            "nvidia.com/gpu resource)"
        )
    if components.gpu_operator.enabled and not any(n.gpu for n in nodes.values()):
        if components.vllm:
            errors.append(
                "nodes: no node is marked gpu: true but components.vllm is not empty"
            )
        else:
            warnings.append(
                "components.gpu_operator: enabled but no node is marked gpu: true, "
                "so the operator will install a driver and find no device"
            )

    # -- ports -------------------------------------------------------------- #
    port_owners: list[tuple[str, int]] = [("cluster.registry", cluster.registry.node_port)]
    for name, comp in components.placements():
        port = getattr(comp, "node_port", None)
        if comp.enabled and port:
            port_owners.append((f"components.{name}", int(port)))
    for instance in components.vllm:
        if instance.node_port is not None:
            port_owners.append((f"components.vllm[{instance.name}]", instance.node_port))

    seen: dict[int, str] = {}
    for owner, port in port_owners:
        if port not in NODEPORT_RANGE:
            errors.append(
                f"{owner}.node_port: {port} is outside the NodePort range "
                f"{NODEPORT_RANGE.start}-{NODEPORT_RANGE.stop - 1}"
            )
        if port in seen:
            errors.append(
                f"{owner}.node_port: {port} is already used by {seen[port]}"
            )
        else:
            seen[port] = owner

    # -- kube version ------------------------------------------------------- #
    supported = supported_kube_versions()
    if supported:
        if cluster.kube_version not in supported:
            errors.append(
                f"cluster.kube_version: {cluster.kube_version!r} is not installable by "
                f"the pinned kubespray. Supported: {', '.join(supported)}."
            )
    else:  # pragma: no cover - only when the submodule is missing
        warnings.append(
            f"cluster.kube_version: could not check {cluster.kube_version!r} "
            f"against {CHECKSUMS.relative_to(REPO)} (file not readable)"
        )

    # -- misc --------------------------------------------------------------- #
    addresses = {n.address for n in nodes.values()}
    if cluster.api_address not in addresses:
        warnings.append(
            f"cluster.api_address: {cluster.api_address} is not any node's address; "
            "make sure it is a VIP that reaches the control plane"
        )
    if ssh.password:
        where = str(cluster.name)
        warnings.append(
            f"ssh.password: stored in clear text in the config for cluster "
            f"{where!r}; prefer ssh.private_key for anything but a lab"
        )
    if not ssh.password and not ssh.private_key:
        warnings.append(
            "ssh: no password or private_key set; kubespray will rely on an "
            "already-authorised key or ssh-agent on every node"
        )
    if not components.enabled_names:
        warnings.append("components: nothing is enabled, so apply would only build the cluster")

    return errors, warnings


def _check_nodes(
    names: tuple[str, ...], nodes: Mapping[str, Node], where: str, errors: list[str]
) -> None:
    for name in names:
        if name not in nodes:
            errors.append(
                f"{where}: unknown node {name!r}. Declared nodes: "
                f"{', '.join(nodes)}."
            )


def supported_kube_versions() -> tuple[str, ...]:
    """Versions the pinned kubespray can install, from its checksum table."""
    try:
        data = yaml.safe_load(CHECKSUMS.read_text(encoding="utf-8")) or {}
    except OSError:
        return ()
    block = ((data.get("kubelet_checksums") or {}).get("amd64") or {})
    return tuple(str(version) for version in block)


# --------------------------------------------------------------------------- #
# Parsing helpers
# --------------------------------------------------------------------------- #


def _require_mapping(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping, got {type(value).__name__}")
    return value


def _reject_unknown(data: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(
            f"{where}: unknown key(s) {', '.join(repr(k) for k in unknown)}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )


def _require(data: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in data or data[key] is None:
        raise ConfigError(f"{where}.{key}: required key is missing")
    return data[key]


def _as_int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: expected an integer, got {value!r}")
    return value


def _as_bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: expected true/false, got {value!r}")
    return value


def _as_str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: expected a non-empty string, got {value!r}")
    return value.strip()


def _optional_str(value: Any, where: str) -> str | None:
    if value is None:
        return None
    return _as_str(value, where)


def _as_str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{where}: expected a list, got {type(value).__name__}")
    out: list[str] = []
    for index, item in enumerate(value):
        text = _as_str(item, f"{where}[{index}]")
        if text in out:
            raise ConfigError(f"{where}: duplicate entry {text!r}")
        out.append(text)
    return tuple(out)


def _as_ipv4(value: str, where: str) -> str:
    try:
        ipaddress.IPv4Address(value)
    except ValueError as exc:
        raise ConfigError(f"{where}: expected an IPv4 address, got {value!r}") from exc
    return value


def _as_cidr(value: Any, where: str) -> str:
    text = _as_str(value, where)
    try:
        ipaddress.ip_network(text, strict=False)
    except ValueError as exc:
        raise ConfigError(f"{where}: expected a CIDR block, got {text!r}") from exc
    return text


def _as_quantity(value: Any, where: str) -> str:
    text = _as_str(value, where)
    if not QUANTITY.match(text):
        raise ConfigError(
            f"{where}: expected a Kubernetes quantity such as 10Gi, got {text!r}"
        )
    return text


def _as_node_port(value: Any, where: str) -> int:
    port = _as_int(value, where)
    if port not in NODEPORT_RANGE:
        raise ConfigError(
            f"{where}: {port} is outside the NodePort range "
            f"{NODEPORT_RANGE.start}-{NODEPORT_RANGE.stop - 1}"
        )
    return port


def _parse_labels(raw: Any, where: str) -> dict[str, str]:
    data = _require_mapping(raw, where)
    labels: dict[str, str] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f"{where}: label keys must be non-empty strings")
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ConfigError(
                f"{where}.{key}: expected a string or an integer, got {value!r}"
            )
        labels[key.strip()] = str(value).strip()
    return labels
