"""The E2 terminator the gNB and NORI dial is read from the RIC Service.

Why this file exists: this testbed's near-RT RIC was reinstalled from a different
ric-dep release, and the E2 SCTP Service port moved from 36421 to 36422.  The
runner used to bake 36421 in (a module constant), so the gNB would have come up,
logged nothing an operator would search for, and simply never sent E2.  The port
now comes from the Service, exactly like the ClusterIP.
"""

from __future__ import annotations

from pathlib import Path

from runner import addressing, config, preflight
from runner.steps import build_deploy
from tests.conftest import reference_config

ADDR = "10.233.16.5"
PORT = "36422"


class _Stub:
    """A Runner that answers the two jsonpath reads `resolve_e2term` makes."""

    def __init__(self, addr: str | None, port: str | None) -> None:
        self.addr = addr
        self.port = port
        self.calls: list[list[str]] = []

    def capture(self, argv, **kwargs):  # noqa: ANN001 - tiny test double
        self.calls.append(list(argv))
        cmd = " ".join(argv)
        if "clusterIP" in cmd:
            return self.addr or ""
        if "ports" in cmd:
            return self.port or ""
        return ""

    def ok(self, argv, **kwargs):  # noqa: ANN001 - tiny test double
        return True


def test_the_port_comes_from_the_service() -> None:
    addr, port = preflight.resolve_e2term(_Stub(ADDR, PORT))

    assert (addr, port) == (ADDR, PORT)


def test_an_unreadable_port_falls_back_to_the_documented_default() -> None:
    addr, port = preflight.resolve_e2term(_Stub(ADDR, None))

    assert addr == ADDR
    assert port == preflight.E2TERM_PORT


def test_a_missing_service_yields_no_address() -> None:
    addr, port = preflight.resolve_e2term(_Stub(None, None))

    assert addr is None
    # The port still has a value: the caller decides what to do without an
    # address, and a "None" port would be a second failure mode to handle.
    assert port == preflight.E2TERM_PORT


def test_the_gnb_step_takes_the_endpoint_from_the_rendered_datastore() -> None:
    """E2 lives in the O1 datastore since 26.10, so the endpoint is a render-time
    substitution -- the helm step must NOT carry it (a second source would let
    the two drift). The step still hands the post-renderer the DU slice list."""
    raw = reference_config()
    raw["xapps"] = []  # the xApp step reads rendered descriptors from disk
    plan = addressing.build(config.parse(raw))
    deploy = build_deploy(
        plan,
        Path("/tmp/does-not-matter"),
        e2term_addr=ADDR,
        e2term_port=PORT,
    )

    step = next(s for s in deploy.steps if s.name == "gnb-gnb1")
    helm = next(c for c in step.commands if c.argv[0] == "helm")
    assert "OCUDU_O1_E2_ADDR" not in helm.env
    assert "OCUDU_O1_E2_PORT" not in helm.env
    # `sst:min:max:ded:priority`, one per slice the scenario serves.
    assert helm.env["OCUDU_O1_DU_SLICES"].split(";")[0].count(":") == 4


def test_the_nori_step_reports_the_resolved_endpoint() -> None:
    raw = reference_config()
    raw["xapps"] = []
    raw["nori"] = {"enabled": True, "node": "worker-1"}
    plan = addressing.build(config.parse(raw))
    deploy = build_deploy(
        plan, Path("/tmp/does-not-matter"), e2term_addr=ADDR, e2term_port=PORT
    )

    step = next(s for s in deploy.steps if s.name == "nori")
    assert f"{ADDR}:{PORT}" in step.commands[0].note
