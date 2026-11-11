"""``status``: report what Argo says, and nothing else.

The health of the 5G stack is Argo's job (``ops/scripts/*.sh`` + the reconcile
loop).  Re-running those gates here would be a second implementation of the same
truth, free to drift from the first.  So this module only *reads*:

* the recent Workflows, with their phase and duration;
* whether the reconcile CronWorkflow is suspended.

``--settle`` (in the CLI) submits one extra Workflow through the same
WorkflowTemplate, which is the supported way to ask for a fresh verdict.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .sh import Runner

ARGO_NAMESPACE = "argo"
CRON_NAME = "ka6g-reconcile"
TEMPLATE_NAME = "ka6g-ops"


@dataclass(frozen=True)
class WorkflowSummary:
    name: str
    phase: str
    started: str
    finished: str


def workflows(sh: Runner, *, limit: int = 10) -> list[WorkflowSummary]:
    raw = sh.capture(
        ["kubectl", "-n", ARGO_NAMESPACE, "get", "workflow", "-o", "json"], check=False
    )
    if not raw:
        return []
    try:
        items = json.loads(raw).get("items", [])
    except json.JSONDecodeError:
        return []

    summaries = [
        WorkflowSummary(
            name=item.get("metadata", {}).get("name", "?"),
            phase=item.get("status", {}).get("phase", "Unknown"),
            started=_short(item.get("status", {}).get("startedAt", "")),
            finished=_short(item.get("status", {}).get("finishedAt", "")),
        )
        for item in items
    ]
    summaries.sort(key=lambda w: w.started, reverse=True)
    return summaries[:limit]


@dataclass(frozen=True)
class CronState:
    schedule: str
    suspended: bool
    last_schedule: str


def cron_state(sh: Runner) -> CronState | None:
    """The reconcile CronWorkflow, or ``None`` when it is not installed.

    Read as JSON rather than with a jsonpath on `.spec.suspend`: an UNSET
    `suspend` produces an empty string, which used to be indistinguishable from
    "the object does not exist" -- so a healthy, running loop was reported as
    "not installed".  Absent means false (the CRD defaults it), and only a
    failed read means missing.
    """
    raw = sh.capture(
        ["kubectl", "-n", ARGO_NAMESPACE, "get", "cronworkflow", CRON_NAME, "-o", "json"],
        check=False,
    )
    if not raw:
        return None
    try:
        document = json.loads(raw)
    except json.JSONDecodeError:
        return None
    spec = document.get("spec") or {}
    schedules = spec.get("schedules") or ([spec["schedule"]] if spec.get("schedule") else [])
    return CronState(
        schedule=", ".join(schedules) or "?",
        suspended=bool(spec.get("suspend", False)),
        last_schedule=_short((document.get("status") or {}).get("lastScheduleTime", "")),
    )


def submit_once(sh: Runner, *, dry_run: bool) -> None:
    """Ask for one fresh verdict through the same template the cron uses."""
    import yaml

    document = {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Workflow",
        "metadata": {"generateName": "ka6g-settle-", "namespace": ARGO_NAMESPACE},
        "spec": {
            "workflowTemplateRef": {"name": TEMPLATE_NAME},
            "arguments": {
                "parameters": [{"name": "dryRun", "value": "true" if dry_run else "false"}]
            },
        },
    }
    import subprocess

    payload = yaml.safe_dump(document)
    print("Submitting one-off Workflow from the ka6g-ops template ...")
    result = subprocess.run(
        ["kubectl", "create", "-f", "-"],
        input=payload,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "kubectl create failed")
    print(result.stdout.strip())


def _short(timestamp: str) -> str:
    # RFC3339 -> "2026-11-10 12:34:56" (drop the seconds fraction and zone).
    if not timestamp:
        return ""
    return timestamp.replace("T", " ")[:19]
