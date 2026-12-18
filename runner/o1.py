"""O1: register the OCUDU gNB functions with the SMO's call-home server.

The gNB exposes O1 as a NETCONF server and, instead of being mounted by the SMO,
dials the SMO with **Call Home**. SDNC authorises a call-home session against
its own allow-list, so a gNB it does not know is refused — the log says
``Repeating rejection of unlisted device`` — and nothing ever appears in ODLUX.

WHY A KEY PER FUNCTION
----------------------
All OCUDU functions run the same netconf image, and that image carries ONE baked
SSH host key. ODL identifies a call-home device **by that key**, so three
functions presenting the same key are one device: the first session mounts and
the others are dropped with ``SSH channel unexpected EOF`` (measured 2026-12-01
on a CU/DU split — the CU-UP won and the CU-CP/DU never appeared). Each function
therefore gets its own keypair.

The keypair lives in a Secret (``<deploy>-netconf-hostkey``) rather than in the
pod, for two reasons: it survives pod restarts — otherwise every restart would
need a new registration — and the runner can read the public key back to
register it, without guessing what the pod will look like.

WHAT IS REUSED
--------------
Authorisation is not multiplied per gNB more than it must be. Every OCUDU device
shares ONE NETCONF credential (user ``root`` + the ``ocudu-netconf-auth``
password, which is exactly what the netconf sidecar's init container installs),
and the allow-list is **reconciled**, not appended to: entries this runner owns
whose function has left the plan are deleted. A testbed that has hosted ten gNBs
does not carry ten stale authorisations.

Model in SDNC (``odl-netconf-callhome-server``, read from the live instance):

    netconf-callhome-server:
      global:
        credentials {username, passwords}
        accept-all-ssh-keys
        mount-point-naming-strategy      # IP_PORT | IP_ONLY
      allowed-devices:
        device[]:
          unique-id                      # list key, ours: "ocudu-<deploy>"
          ssh-client-params:
            host-key                     # BASE-64 public key
            credentials {username, passwords}
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from .addressing import AddressPlan
from .errors import RenderError
from .sh import Runner

#: Where the SMO lives.  Constants, not configuration: `infra` installs ONAP
#: (`non_rt_ric`) the same way it installs the RIC, so the namespace and the
#: Service names come from that install -- exactly like ``RIC_NAMESPACE`` and
#: ``E2TERM_SERVICE`` in :mod:`runner.preflight`.  The RESTCONF port is read
#: back from the Service, because a chart bump can move it.
SMO_NAMESPACE = "onap"

#: SDNC's RESTCONF Service: where the call-home allow-list is written.
SDNC_SERVICE = "sdnc"
SDNC_PORT_FALLBACK = 8282

#: Secret holding SDNC's RESTCONF credentials (keys: ``login``, ``password``).
SDNC_CREDENTIALS_SECRET = "onap-sdnc-odl-creds"

#: The listener the gNB DIALS, which is not the RESTCONF port above: SDN-R
#: accepts call-home sessions on 4334, the datastore is served on 8282.
CALLHOME_SERVICE = "sdnc-callhome"
CALLHOME_PORT = 4334
CALL_HOME = f"{CALLHOME_SERVICE}.{SMO_NAMESPACE}.svc.cluster.local:{CALLHOME_PORT}"

#: Secret the netconf-server takes its login from. It is created by the gNB
#: step and referenced by the chart as `o1.netconfServer.ssh.passwordSecret`:
#: the server creates the SSH user with it and the O1 adapter logs in with it.
NETCONF_AUTH_SECRET = "ocudu-netconf-auth"

#: NETCONF user the device accepts. Since chart 3.15 the netconf-server creates
#: this user itself (ietf-ssh-server, password auth); `root` is no longer a
#: usable login. It must match `o1.netconfServer.ssh.username` in the values.
NETCONF_USER = "netconf"

#: Host name (and port) the O1 adapter dials. The adapter verifies the server's
#: SSH host key against the `known_hosts` entry in the same Secret, so it must
#: equal `o1.netconfServerAddr` and `o1.o1Port` in the values.
NETCONF_HOST = "localhost"
NETCONF_PORT = 830

#: Prefix of the `unique-id` this runner writes.  It is what makes the
#: allow-list reconcilable: entries outside this namespace are somebody else's
#: and are never touched.
NODE_ID_PREFIX = "ocudu-"

#: The host key the netconf image reads and installs.  It installs *one* key --
#: the first it finds, in the order ed25519, ecdsa, rsa -- so publishing several
#: does not give clients a choice: whichever sorts first wins for everybody.
#: That makes the key type a site-wide decision, and only ECDSA satisfies both
#: clients here.
HOST_KEY_FILES = (
    "ssh_host_ecdsa_key",
    "ssh_host_ecdsa_key.pub",
)

#: The key whose public half is registered in the SMO.  It must be the one the
#: server actually serves, and one the ODL build in ONAP can *decode*:
#: `CallHomeAuthProviderImpl` indexes an allowed device by running
#: `ssh-client-params.host-key` through
#: `org.opendaylight.netconf.callhome.protocol.AuthorizedKeysDecoder`, and that
#: class (ODL 5.0.7) understands only ``ssh-rsa``, ``ssh-dss`` and
#: ``ecdsa-sha2-nistp256``.  An ed25519 server key fails to decode with
#: "Unknown public key encoding: EdDSA", so a device that serves one is
#: unreachable from the SMO no matter what is registered for it.
REGISTERED_KEY_KIND = "ssh_host_ecdsa_key"

CALLHOME_SERVER = "odl-netconf-callhome-server:netconf-callhome-server"
DEVICE_LIST_PATH = (
    "/rests/data/odl-netconf-callhome-server:netconf-callhome-server/allowed-devices"
)


@dataclass(frozen=True)
class Device:
    """One O1 managed element: one OCUDU function."""

    node_id: str
    deploy: str
    gnb: str
    role: str
    namespace: str
    secret: str

    @property
    def mount_point(self) -> str:
        return f"{NODE_ID_PREFIX}{self.node_id}"


def devices(plan: AddressPlan) -> tuple[Device, ...]:
    """Every OCUDU function the plan deploys, in deploy order.

    Monolithic gNB: one device.  CU/DU split: three, one per function — each is
    a separate O1 managed element with its own NETCONF server.
    """
    from .render.gnb import profile as gnb_profile
    from .render.split import components

    pairs = {pair.pair.gnb.id: pair for pair in plan.pairs}
    found: list[Device] = []
    for gnb in plan.testbed.gnbs:
        if gnb.simulated or gnb.kind.value != "ocudu":
            continue  # a simulated radio has no O1, and neither has OAI yet
        if gnb.is_split:
            pair = pairs.get(gnb.id)
            if pair is None:  # pragma: no cover - the plan carries its pairs
                raise RenderError(f"{gnb.id}: no addressing pair, cannot name it")
            for entry in components(pair):
                found.append(
                    Device(
                        node_id=entry.name,
                        deploy=entry.name,
                        gnb=gnb.id,
                        role=entry.role,
                        namespace=gnb.namespace,
                        secret=f"{entry.name}-netconf-hostkey",
                    )
                )
            continue
        deploy = gnb_profile(gnb.kind).deploy
        found.append(
            Device(
                node_id=gnb.id,
                deploy=deploy,
                gnb=gnb.id,
                role="monolithic",
                namespace=gnb.namespace,
                secret=f"{deploy}-netconf-hostkey",
            )
        )
    return tuple(found)


def device_payload(device: Device, public_key: str, password: str) -> dict[str, Any]:
    """The RESTCONF body that authorises one device.

    ``public_key`` is the OpenSSH key *line* (``ssh-ed25519 AAAA…``) the device
    presents: ODL decodes it and indexes the device by the resulting key, so the
    algorithm prefix is part of the identity, not decoration.
    """
    return {
        "odl-netconf-callhome-server:device": [
            {
                "unique-id": device.mount_point,
                "ssh-client-params": {
                    "host-key": public_key,
                    "credentials": {
                        "username": NETCONF_USER,
                        "passwords": [password],
                    },
                },
            }
        ]
    }


def stale_node_ids(existing: tuple[str, ...], desired: tuple[str, ...]) -> tuple[str, ...]:
    """Entries to delete: ours, and no longer planned.

    Only ``ocudu-`` ids are considered — anything else in SDNC's allow-list
    belongs to another user or another testbed and must not be touched. This is
    what keeps the list from growing every time a gNB is renamed or removed.
    """
    desired_set = set(desired)
    return tuple(
        node_id
        for node_id in existing
        if node_id.startswith(NODE_ID_PREFIX) and node_id not in desired_set
    )


# ---------------------------------------------------------------------------
# Cluster I/O
# ---------------------------------------------------------------------------


def _require_ssh_keygen() -> str:
    path = shutil.which("ssh-keygen")
    if not path:  # pragma: no cover - host guard
        raise RenderError(
            "ssh-keygen is required to generate the per-function O1 host keys"
        )
    return path


def secret_exists(run: Runner, namespace: str, secret: str) -> bool:
    if run.dry_run:
        return False
    result = run.run(
        ["kubectl", "-n", namespace, "get", "secret", secret],
        check=False,
        capture=True,
        quiet=True,
    )
    return bool(result and result.returncode == 0)


def public_key_from_secret(run: Runner, namespace: str, secret: str) -> str:
    """The registered public key line, base64-encoded as a Secret value."""
    return run.capture(
        [
            "kubectl",
            "-n",
            namespace,
            "get",
            "secret",
            secret,
            "-o",
            f"jsonpath={{.data.{REGISTERED_KEY_KIND}\\.pub}}",
        ]
    ).strip()


def ensure_host_keys(run: Runner, device: Device) -> None:
    """Create the function's keypair once, and never rotate it.

    Rotation would silently break the registration that already points at the
    old public key, so an existing Secret is left exactly as it is -- except for
    a missing `known_hosts` entry, which is added: the O1 adapter verifies the
    server against it, and a Secret created before that entry existed would
    otherwise mount a directory the adapter cannot verify anything with.
    """
    if secret_exists(run, device.namespace, device.secret):
        _ensure_known_hosts(run, device)
        return
    if run.dry_run:
        # Nothing is executed in a dry run, so there is no key file to package:
        # say what would happen and leave the filesystem alone.
        print(
            f"  DRY-RUN would generate {len(HOST_KEY_FILES)//2} host keys into "
            f"{device.namespace}/{device.secret} (reused if it already exists)"
        )
        return
    keygen = _require_ssh_keygen()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for args in (
            ["-t", "ecdsa", "-b", "256", "-N", "", "-C", device.mount_point],
        ):
            run.run(
                [keygen, *args, "-f", str(directory / "key")],
                capture=True,
                quiet=True,
                note=f"generate the {args[1]} host key for {device.deploy}",
            )
            produced = directory / "key"
            stem = {
                "ecdsa": "ssh_host_ecdsa_key",
            }[args[1]]
            produced.rename(directory / stem)
            (directory / "key.pub").rename(directory / f"{stem}.pub")

        # The O1 adapter verifies the netconf-server's host key against this
        # entry, and the chart mounts the same Secret at /etc/netconf-ssh for
        # both containers. The bracket form is required off port 22.
        public = (directory / "ssh_host_ecdsa_key.pub").read_text(encoding="utf-8").split()
        known_hosts = directory / "known_hosts"
        known_hosts.write_text(
            f"[{NETCONF_HOST}]:{NETCONF_PORT} {public[0]} {public[1]}\n",
            encoding="utf-8",
        )
        files = [
            f"--from-file={name}={directory / name}"
            for name in (*HOST_KEY_FILES, "known_hosts")
        ]
        manifest = run.capture(
            [
                "kubectl",
                "-n",
                device.namespace,
                "create",
                "secret",
                "generic",
                device.secret,
                *files,
                "--dry-run=client",
                "-o",
                "yaml",
            ]
        )
        manifest_path = directory / "secret.yaml"
        manifest_path.write_text(manifest, encoding="utf-8")
        run.run(
            ["kubectl", "-n", device.namespace, "apply", "-f", str(manifest_path)],
            capture=True,
            quiet=True,
            note=f"store the host keys of {device.deploy} (survives pod restarts)",
        )


def _ensure_known_hosts(run: Runner, device: Device) -> None:
    """Make an existing host-key Secret match what the server actually serves.

    Additive for the keys themselves -- the ECDSA keypair is never regenerated,
    so a registration that already points at it stays valid. Two corrections are
    applied to Secrets created by an older version:

    * the adapter's `known_hosts` entry, pinned to the ECDSA key (the adapter
      verifies the server against it, and it must name the key that is served);
    * the ed25519 keypair is *removed*, because the netconf-server installs the
      first key it finds in the order ed25519, ecdsa, rsa. Leaving it in place
      makes the server serve an ed25519 identity that ODL cannot decode, which
      shows up as ``Unknown public key encoding: EdDSA`` on the SMO side and
      ``SSH key exchange error`` on the gNB side.
    """
    if run.dry_run:
        print(
            f"  DRY-RUN would add a known_hosts entry to "
            f"{device.namespace}/{device.secret} if it is missing"
        )
        return

    public_b64 = run.capture(
        [
            "kubectl",
            "-n",
            device.namespace,
            "get",
            "secret",
            device.secret,
            "-o",
            "jsonpath={.data.ssh_host_ecdsa_key\\.pub}",
        ]
    ).strip()
    if not public_b64:  # pragma: no cover - malformed Secret
        return
    parts = (base64.b64decode(public_b64).decode(encoding="utf-8").split())
    if len(parts) < 2:  # pragma: no cover - malformed key
        return
    entry = f"[{NETCONF_HOST}]:{NETCONF_PORT} {parts[0]} {parts[1]}\n"

    current_b64 = run.capture(
        [
            "kubectl",
            "-n",
            device.namespace,
            "get",
            "secret",
            device.secret,
            "-o",
            "jsonpath={.data.known_hosts}",
        ]
    ).strip()
    current = base64.b64decode(current_b64).decode(encoding="utf-8") if current_b64 else ""
    data: dict[str, str | None] = {"known_hosts": base64.b64encode(entry.encode()).decode()}
    if current == entry:
        del data["known_hosts"]
    # `null` in a merge patch deletes the key; absent keys are a no-op.
    data["ssh_host_ed25519_key"] = None
    data["ssh_host_ed25519_key.pub"] = None

    patch = json.dumps({"data": data})
    run.run(
        [
            "kubectl",
            "-n",
            device.namespace,
            "patch",
            "secret",
            device.secret,
            "--type=merge",
            "-p",
            patch,
        ],
        capture=True,
        quiet=True,
        note=f"set the known_hosts entry the O1 adapter verifies for {device.deploy}",
    )


def read_password(run: Runner, namespace: str) -> str:
    value = run.capture(
        [
            "kubectl",
            "-n",
            namespace,
            "get",
            "secret",
            NETCONF_AUTH_SECRET,
            "-o",
            "jsonpath={.data.password}",
        ]
    ).strip()
    return base64.b64decode(value).decode() if value else ""


def target(run: Runner) -> SdncTarget | None:
    """SDNC's RESTCONF endpoint, read from the cluster; ``None`` without an SMO.

    Read rather than configured, for the same reason :func:`resolve_e2term`
    reads the RIC's Service: `infra` installs the SMO, and a chart bump can move
    the port.  A missing Service is not an error -- a testbed without ONAP is a
    valid deployment -- so the caller decides: the ``o1`` step skips itself with
    a warning, while an explicit ``runner o1 status`` reports the absence.
    """
    raw = run.capture(
        [
            "kubectl",
            "-n",
            SMO_NAMESPACE,
            "get",
            "service",
            SDNC_SERVICE,
            "-o",
            "jsonpath={.spec.ports[0].port}",
        ],
        check=False,
    )
    text = (raw or "").strip()
    if not text:
        # The Service name is the truth, the port is an optimisation: read it
        # when possible, fall back only for a Service that really is there.
        if not run.ok(["kubectl", "-n", SMO_NAMESPACE, "get", "service", SDNC_SERVICE]):
            return None
        port = SDNC_PORT_FALLBACK
    else:
        try:
            port = int(text)
        except ValueError:
            port = SDNC_PORT_FALLBACK
    return SdncTarget(
        namespace=SMO_NAMESPACE,
        service=SDNC_SERVICE,
        port=port,
        credentials_secret=SDNC_CREDENTIALS_SECRET,
    )


@dataclass(frozen=True)
class SdncTarget:
    """Where SDNC's RESTCONF is, and how to authenticate."""

    namespace: str
    service: str
    port: int
    credentials_secret: str
    def credentials(self, run: Runner) -> tuple[str, str]:
        def field(name: str) -> str:
            value = run.capture(
                [
                    "kubectl",
                    "-n",
                    self.namespace,
                    "get",
                    "secret",
                    self.credentials_secret,
                    "-o",
                    f"jsonpath={{.data.{name}}}",
                ]
            ).strip()
            return base64.b64decode(value).decode() if value else ""

        return field("login"), field("password")


@contextmanager
def _port_forward(run: Runner, target: SdncTarget) -> Iterator[str]:
    """A local port that reaches SDNC's RESTCONF, closed on the way out.

    The SMO's container image has no curl (verified), so the call is made from
    the host: the runner already drives this cluster with kubectl, and this
    avoids deploying a helper pod just to send four requests.
    """
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    if run.dry_run:
        yield f"http://127.0.0.1:{port}"
        return
    process = subprocess.Popen(
        [
            "kubectl",
            "-n",
            target.namespace,
            "port-forward",
            f"svc/{target.service}",
            f"{port}:{target.port}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.4)
        yield base
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            process.kill()


class Sdnc:
    """Minimal RESTCONF client for the call-home server's datastore."""

    def __init__(self, base: str, user: str, password: str, *, verbose: bool = True):
        self.base = base
        self._auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.verbose = verbose

    def _call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json", "Authorization": f"Basic {self._auth}"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            status = exc.code
        except urllib.error.URLError as exc:  # pragma: no cover - transport
            raise RenderError(f"SDNC {method} {path}: {exc}") from exc
        parsed: Any = None
        if payload:
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                parsed = payload.decode(errors="replace")
        if self.verbose:
            print(f"  {method} {path} -> {status}", flush=True)
        return status, parsed

    def get(self, path: str) -> Any:
        status, payload = self._call("GET", path)
        if status == 404:
            return None
        if status >= 400:
            raise RenderError(f"SDNC GET {path} failed: {status} {payload}")
        return payload

    def put(self, path: str, body: Any) -> None:
        status, payload = self._call("PUT", path, body)
        if status >= 400:
            raise RenderError(f"SDNC PUT {path} failed: {status} {payload}")

    def delete(self, path: str) -> None:
        status, payload = self._call("DELETE", path)
        if status >= 400 and status != 404:
            raise RenderError(f"SDNC DELETE {path} failed: {status} {payload}")

    # -- call-home server model -------------------------------------------

    def global_config(self) -> Any:
        return self.get(f"/rests/data/{CALLHOME_SERVER}?content=config")

    def allowed_nodes(self) -> tuple[str, ...]:
        payload = self.get(f"{DEVICE_LIST_PATH}?content=config")
        if not payload:
            return ()
        devices = payload.get("odl-netconf-callhome-server:allowed-devices", {})
        return tuple(
            entry.get("unique-id") for entry in devices.get("device", []) if entry
        )

    def put_global(self, *, username: str, password: str) -> None:
        """One credential for every device; per-device keys carry the identity.

        ``accept-all-ssh-keys`` is explicitly false: once the allow-list is
        populated, accepting anything that presents the shared password would
        let any container mount into the SMO.
        """
        self.put(
            f"/rests/data/{CALLHOME_SERVER}",
            {
                CALLHOME_SERVER: {
                    "global": {
                        "credentials": {
                            "username": username,
                            "passwords": [password],
                        },
                        "accept-all-ssh-keys": False,
                        "mount-point-naming-strategy": "IP_ONLY",
                    }
                }
            },
        )

    def put_device(self, device: Device, public_key: str, password: str) -> None:
        self.put(
            f"{DEVICE_LIST_PATH}/device={device.mount_point}",
            device_payload(device, public_key, password),
        )

    def delete_device(self, mount_point: str) -> None:
        self.delete(f"{DEVICE_LIST_PATH}/device={mount_point}")

    def mounts(self) -> tuple[str, ...]:
        payload = self.get("/apidoc/openapi3/apis/mounts")
        if not isinstance(payload, list):
            return ()
        return tuple(entry.get("instance", "") for entry in payload)


# ---------------------------------------------------------------------------
# The operations
# ---------------------------------------------------------------------------


def register(
    plan: AddressPlan,
    run: Runner,
    target: SdncTarget,
) -> None:
    """Make SDNC authorise every OCUDU function this plan deploys."""
    wanted = devices(plan)
    if not wanted:
        print("o1: no OCUDU gNB in this plan — nothing to register")
        return

    print(f"o1: {len(wanted)} OCUDU function(s) to authorise in {target.namespace}")
    for device in wanted:
        ensure_host_keys(run, device)

    if run.dry_run:
        print("o1: dry run — the host keys would be created, SDNC left untouched")
        return

    passwords: dict[str, str] = {}
    for namespace in {device.namespace for device in wanted}:
        password = read_password(run, namespace)
        if not password:
            raise RenderError(
                f"{namespace}/{NETCONF_AUTH_SECRET} has no password; the gNB step "
                f"creates it, so run that first"
            )
        passwords[namespace] = password
    public_keys = {
        device.mount_point: _key_body(
            public_key_from_secret(run, device.namespace, device.secret)
        )
        for device in wanted
    }
    user, smo_password = target.credentials(run)

    with _port_forward(run, target) as base:
        sdnc = Sdnc(base, user, smo_password)
        sdnc.put_global(
            username=NETCONF_USER,
            password=passwords[wanted[0].namespace],
        )
        for device in wanted:
            sdnc.put_device(
                device,
                public_keys[device.mount_point],
                passwords[device.namespace],
            )
        for stale in stale_node_ids(
            sdnc.allowed_nodes(), tuple(d.mount_point for d in wanted)
        ):
            print(f"  removing stale authorisation {stale}")
            sdnc.delete_device(stale)
        print(f"o1: allow-list is now {sdnc.allowed_nodes()}")


def _key_body(pubkey_b64: str) -> str:
    """'' -> ''; a base64 Secret value -> the base64 body ODL matches on.

    The Secret stores the whole ``.pub`` line (``ssh-rsa AAAA… comment``),
    base64-encoded because that is how a Kubernetes Secret holds it.  ODL wants
    only the middle field: ``CallHomeAuthProviderImpl`` indexes an allowed device
    by running ``ssh-client-params.host-key`` through
    ``AuthorizedKeysDecoder.decodePublicKey``, which base64-decodes that string
    and reads the algorithm out of the blob -- it does *not* accept the
    ``ssh-rsa`` prefix (the operational datastore shows the same base64-only
    form for the keys devices present).  Two further constraints follow from the
    decoder's algorithm table, which only knows ``ssh-rsa``, ``ssh-dss`` and
    ``ecdsa-sha2-nistp256``: an **ed25519** key can never be authorised, and a
    bare ``ssh-ed25519`` line cannot be parsed while a bare body can.
    """
    if not pubkey_b64:
        return ""
    decoded = base64.b64decode(pubkey_b64).decode(errors="replace").strip()
    parts = decoded.split()
    return parts[1] if len(parts) >= 2 else decoded


def status(plan: AddressPlan, run: Runner, target: SdncTarget) -> int:
    """Report what SDNC has authorised and what it has actually mounted."""
    wanted = devices(plan)
    user, password = target.credentials(run)
    with _port_forward(run, target) as base:
        sdnc = Sdnc(base, user, password)
        allowed = sdnc.allowed_nodes()
        mounted = sdnc.mounts()
    print(f"authorised devices: {len(allowed)}")
    for node_id in allowed:
        print(f"  {node_id}")
    print(f"mounted: {len(mounted)}")
    for instance in mounted:
        print(f"  {instance}")
    missing = [d for d in wanted if d.mount_point not in allowed]
    if missing:
        print("not authorised: " + ", ".join(d.mount_point for d in missing))
        return 1
    return 0


def deregister(
    plan: AddressPlan, run: Runner, target: SdncTarget, *, everything: bool = False
) -> None:
    """Remove this plan's authorisations (teardown).

    ``everything`` removes every ``ocudu-`` entry whatever the plan says.  That
    is what ``destroy-all`` needs: the authorisations that are live may belong
    to a scenario other than the file it was given.  Other users' entries are
    still left alone -- ``stale_node_ids`` only ever returns ids this runner
    owns.
    """
    wanted = devices(plan)
    if not wanted and not everything:
        return
    mounts = () if everything else tuple(device.mount_point for device in wanted)
    user, password = target.credentials(run)
    if run.dry_run:
        for mount_point in mounts:
            print(f"DRY-RUN would remove {mount_point}")
        return
    with _port_forward(run, target) as base:
        sdnc = Sdnc(base, user, password)
        existing = sdnc.allowed_nodes()
        if everything:
            for mount_point in stale_node_ids(existing, ()):
                sdnc.delete_device(mount_point)
            return
        for mount_point in mounts:
            if mount_point in existing:
                sdnc.delete_device(mount_point)
