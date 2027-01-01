"""ka6g-openran scenario runner.

Reads one site-specific file (``testbed.yaml``) and converges a Kubernetes
cluster to the mobile-network deployment it describes:

    transport (optional, singleton) -> cores -> gNBs -> xApps -> Argo

Everything that is *internal* to the ka6g architecture (the 172.21.0.0/16
N2/N3 plan, the 10.0.x emulated-access subnets, ports, namespaces) is derived
by :mod:`runner.addressing`; the user never types it.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
