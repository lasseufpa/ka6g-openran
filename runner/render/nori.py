"""NORI (ns-3) Deployment, generated from the testbed description.

NORI is the simulated RAN: ns-3 runs a scenario and speaks E2 to the same
near-RT RIC as the real gNB.  It ships as a **plain manifest**
(``ran-helm-charts/nori/deployment.yaml``), not a chart, so there is nothing for
Helm to template -- and that file hardcodes what the runner now owns:

===========================  ==========================================
hardcoded                    who decides it now
===========================  ==========================================
``nodeSelector: wk00``       ``nori.node``
``image: <registry>/nori``   ``cluster.registry``
``namespace: ran``           ``nori.namespace``
``--simTime`` / scenario     ``nori.command`` / ``nori.args``
``--ipE2TermRic=10.233.x``   the RIC Service ClusterIP, resolved here
===========================  ==========================================

The invocation itself is the scenario author's, so it is taken verbatim from
the config.  Only the E2 target is appended, because a stale one is invisible:
the pod starts, ns-3 runs, and the simulator simply never attaches.

This module returns a dict; :func:`runner.render.write` is the only writer.
"""

from __future__ import annotations

from typing import Any

from ..addressing import AddressPlan
from ..preflight import E2TERM_PORT
from ..errors import RenderError

#: Deployment name the gate script and the destroy step look for.
NORI_DEPLOY = "nori"

#: Image the build pipeline pushes into the local registry (``image/build.sh``).
NORI_IMAGE_REPO = "nori"
NORI_IMAGE_TAG = "latest"

#: Annotation recording which E2 terminator this Deployment was rendered for.
#: The pods restart on their own and the log stops mentioning it, so an operator
#: debugging "why is NORI not connected" needs the target visible on the object.
ANNOTATION_E2 = "ka6g-testbed/e2-terminator"


def _e2_flags(e2term_addr: str | None, e2term_port: str = E2TERM_PORT) -> list[str]:
    """The flags that make the simulator attach to the RIC -- or say why not."""
    if not e2term_addr:
        return ["--enableE2=False"]
    return [
        "--enableE2=True",
        f"--ipE2TermRic={e2term_addr}",
        f"--ipE2TermRicPort={e2term_port}",
    ]


def _invocation(
    command: tuple[str, ...], args: tuple[str, ...], flags: list[str]
) -> tuple[list[str], list[str]]:
    """Fold the E2 flags into the configured invocation.

    Two shapes have to work, and they are not interchangeable:

    ``["/bin/bash", "-c", "cd ... && ./ns3 run X -- --simTime=0"]``
        a shell string: the flags belong INSIDE the script text.  Appending them
        as extra argv elements would make them ``$0``/``$1`` of the script and
        the simulator would never see them.

    ``["./ns3", "run", "X", "--", "--simTime=0"]``
        a plain argv: the flags are appended as further elements.

    They go LAST in both cases, so they win over anything the scenario text sets
    (ns-3's CommandLine keeps the last value): the E2 endpoint is not something
    a scenario file gets to disagree with.
    """
    argv = list(args)
    if argv and argv[0] in {"-c", "-ec", "-lc"} and command:
        argv[-1] = f"{argv[-1]} {' '.join(flags)}"
    else:
        argv.extend(flags)
    return list(command), argv


def render(
    plan: AddressPlan, *, e2term_addr: str | None = None, e2term_port: str = E2TERM_PORT
) -> dict[str, Any]:
    """The NORI Deployment for this scenario.

    ``e2term_addr``/``e2term_port`` are resolved at runtime from the RIC Service
    (a ClusterIP and an SCTP port, so neither can be a constant -- a RIC
    reinstall moves both).  When the address is unknown -- ``render`` offline,
    before the RIC exists -- the manifest is still produced, with E2 disabled and
    an annotation saying so, rather than falling back to whatever address happens
    to be baked into the binary's default.
    """
    nori = plan.testbed.nori
    if not nori.enabled:  # pragma: no cover - guarded by the caller
        raise RenderError("nori is disabled: nothing to render")
    if not nori.node:  # pragma: no cover - guarded by config validation
        raise RenderError("nori.node is required to place the simulator")

    command, args = _invocation(
        nori.command, nori.args, _e2_flags(e2term_addr, e2term_port)
    )

    annotations = {
        # Address AND port: the annotation marks what this object was rendered
        # for, and a re-install of the RIC can change either one.
        ANNOTATION_E2: f"{e2term_addr}:{e2term_port}" if e2term_addr else "unresolved",
        "app.kubernetes.io/part-of": "ka6g-testbed",
    }

    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": NORI_DEPLOY,
            "namespace": nori.namespace,
            "labels": {"app": NORI_DEPLOY, "app.kubernetes.io/part-of": "ka6g-testbed"},
        },
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": NORI_DEPLOY}},
            "template": {
                "metadata": {"labels": {"app": NORI_DEPLOY}, "annotations": annotations},
                "spec": {
                    # Same node content as the hand-maintained manifest, but
                    # selected by the config instead of being frozen.
                    "nodeSelector": {"kubernetes.io/hostname": nori.node},
                    "containers": [
                        {
                            "name": NORI_DEPLOY,
                            "image": (
                                f"{plan.testbed.cluster.registry}/"
                                f"{NORI_IMAGE_REPO}:{NORI_IMAGE_TAG}"
                            ),
                            "imagePullPolicy": "Always",
                            "command": command,
                            "args": args,
                            # ns-3 is single-threaded and CPU bound: the limits
                            # are what the simulator actually needs, not padding.
                            "resources": {
                                "requests": {"memory": "4Gi", "cpu": "2"},
                                "limits": {"memory": "16Gi", "cpu": "8"},
                            },
                        }
                    ],
                },
            },
        },
    }
