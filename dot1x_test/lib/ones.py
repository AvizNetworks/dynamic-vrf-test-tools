"""REST client for ONES.

Every answer comes back as a `Reply`, which carries the HTTP status, the headers, the envelope's
`data`, and `error.code` — tests branch on the code, never on the message text. `expect()` fails
with the whole answer, because a 500 whose body says what really happened is the common case.

The 802.1X endpoints live under `/fabrics/{fabric}`; so do the tenant endpoints. Paths given to
these methods are relative to that prefix unless they start with `/` twice (`//operations/x`).
"""

import json
import os

import requests
import urllib3

from .leaf import expand_ports

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# The whole suite uses this prefix so that cleanup can find what it made. The tenant name must
# match ^[A-Za-z][A-Za-z0-9_-]{0,11}$, so there is not much room: keep the suffixes short.
TENANT_PREFIX = "t1x"


class Reply:
    """One HTTP answer."""

    def __init__(self, response):
        self.response = response
        self.status = response.status_code
        self.headers = response.headers
        self.text = response.text
        try:
            self.body = response.json() if response.content else None
        except ValueError:
            self.body = None

    @property
    def data(self):
        """The envelope's `data`, or the whole body for the endpoints that do not use one."""
        if isinstance(self.body, dict):
            if "data" in self.body:
                return self.body["data"]
            return self.body
        return self.body

    @property
    def code(self):
        """`error.code`, or None on success."""
        if isinstance(self.body, dict):
            error = self.body.get("error")
            if isinstance(error, dict):
                return error.get("code")
        return None

    @property
    def detail(self):
        if isinstance(self.body, dict):
            error = self.body.get("error")
            if isinstance(error, dict):
                return error.get("detail", "")
        return ""

    @property
    def message(self):
        if isinstance(self.body, dict):
            return self.body.get("message", "")
        return ""

    @property
    def details(self):
        """`data.details`: one entry per invalid field, or per leaf."""
        data = self.data
        if isinstance(data, dict):
            return data.get("details") or []
        return []

    @property
    def fields(self):
        """The field names named in `data.details`."""
        return [d.get("field") for d in self.details if isinstance(d, dict) and d.get("field")]

    @property
    def etag(self):
        return self.headers.get("ETag")

    @property
    def version(self):
        """The version from the ETag, as an int. `"3"`, `W/"3"` and `3` all give 3."""
        tag = (self.etag or "").strip()
        if tag.startswith("W/"):
            tag = tag[2:]
        tag = tag.strip('"')
        return int(tag) if tag.isdigit() else None

    @property
    def job(self):
        data = self.data
        return data.get("job") if isinstance(data, dict) else None

    @property
    def config(self):
        """The configuration object, whether it came from GET (bare) or a write (under `config`)."""
        data = self.data
        if isinstance(data, dict):
            return data.get("config", data)
        return data

    @property
    def warnings(self):
        data = self.data
        return (data.get("warnings") or []) if isinstance(data, dict) else []

    @property
    def warning_codes(self):
        return [w.get("code") for w in self.warnings if isinstance(w, dict)]

    def leaf_states(self):
        """{hostname: state} from `data.job.leaves`."""
        job = self.job or {}
        return {leaf["hostname"]: leaf.get("state") for leaf in job.get("leaves", [])}

    def expect(self, status, code=None):
        assert self.status == status, "expected HTTP {}{}, got {}:\n{}".format(
            status, " " + code if code else "", self.status, self)
        if code is not None:
            assert self.code == code, "expected code {}, got {}:\n{}".format(code, self.code, self)
        return self

    def __str__(self):
        body = json.dumps(self.body, indent=2)[:4000] if self.body is not None else self.text[:2000]
        return "HTTP {}\n{}".format(self.status, body)

    __repr__ = __str__


def planned_ports(operation):
    """The ports one 802.1X plan operation touches.

    The compiler writes ports two different ways, and a test that knows only one of
    them stops checking anything at all rather than failing loudly:

      - *adding* 802.1X is a single PATCH at `/interface` whose **body keys** are the
        ports — `{"swp1": {"dot1x": {...}}, "swp2": {...}}` (`Dot1xOperationCompiler:50`);
      - *removing* it is one DELETE per port at `/interface/<port>/dot1x`
        (`Dot1xOperationCompiler:95`).

    Either form may name a range stanza (`swp1-2`), so both go through `expand_ports`.
    Operations that touch no interface return an empty set.
    """
    path = operation.get("path") or ""
    if not path.startswith("/interface"):
        return set()
    rest = path[len("/interface"):].strip("/")
    if rest:                                    # /interface/<port>/dot1x
        return expand_ports(rest.split("/")[0])
    ports = set()                               # /interface, ports are the body keys
    for key in (operation.get("body") or {}):
        ports |= expand_ports(key)
    return ports


class Ones:
    """The ONES API, scoped to one fabric."""

    # Tenant allocate/release are synchronous calls that push a full NVUE revision to
    # every east-west leaf.  A clean run takes ~60 s, but when one leaf's NVUE REST
    # endpoint hiccups, FM detects the failure (~5 min), rolls that leaf back and
    # retries, up to three attempts — a single PATCH can legitimately run for 20 min.
    # The client must outlast that or a lab flake is reported as a product failure.
    DEFAULT_TIMEOUT = int(os.environ.get("ONES_HTTP_TIMEOUT", "1500"))

    # A read that is only fetching state has no reason to wait that long, and one blunt
    # timeout for everything is a trap: a half-open keep-alive connection on a GET then
    # hangs the whole run for 25 minutes instead of failing in two. Reads get their own,
    # much shorter budget; only the long synchronous writes keep DEFAULT_TIMEOUT.
    READ_TIMEOUT = int(os.environ.get("ONES_HTTP_READ_TIMEOUT", "120"))

    def __init__(self, base_url, token, fabric, timeout=None, verify=False):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.fabric = fabric
        self.timeout = self.DEFAULT_TIMEOUT if timeout is None else timeout
        self.verify = verify
        self.session = requests.Session()
        # A pooled connection the server has quietly dropped shows up as a read timeout on the
        # next request through it. For a GET that is safe to retry — it changes nothing — and
        # retrying turns a lost test into a half-second hiccup. Writes are deliberately excluded:
        # re-sending an allocate or a config PUT is not safe.
        retry = urllib3.util.retry.Retry(
            total=2, connect=2, read=2, status=0, backoff_factor=1,
            allowed_methods=frozenset(["GET"]))
        self.session.mount("https://", requests.adapters.HTTPAdapter(max_retries=retry))
        self.session.mount("http://", requests.adapters.HTTPAdapter(max_retries=retry))

    # ----------------------------------------------------------------- plumbing

    def url(self, path):
        if path.startswith("//"):          # outside the fabric, e.g. //operations/{id}
            return self.base_url + path[1:]
        return "{}/fabrics/{}{}".format(self.base_url, self.fabric, path)

    def request(self, method, path, body=None, headers=None, params=None, raw_body=None):
        sent = {"Authorization": "Bearer " + self.token}
        if body is not None or raw_body is not None:
            sent["Content-Type"] = "application/json"
        sent.update(headers or {})
        timeout = self.READ_TIMEOUT if method == "GET" else self.timeout
        response = self.session.request(
            method, self.url(path),
            data=raw_body if raw_body is not None else (json.dumps(body) if body is not None else None),
            headers=sent, params=params, timeout=timeout, verify=self.verify)
        return Reply(response)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body=body, **kw)

    def put(self, path, body=None, **kw):
        return self.request("PUT", path, body=body, **kw)

    def patch(self, path, body=None, **kw):
        return self.request("PATCH", path, body=body, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)

    # ----------------------------------------------------------------- 802.1X configuration

    CONFIG = "/dot1x/config"

    @staticmethod
    def _write_args(if_match=None, dry_run=False, acknowledge=False, prefer=None,
                    idempotency_key=None):
        headers, params = {}, {}
        if if_match is not None:
            headers["If-Match"] = str(if_match)
        if prefer:
            headers["Prefer"] = prefer
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if dry_run:
            params["dry_run"] = "true"
        if acknowledge:
            params["acknowledgeDisruption"] = "true"
        return headers, params

    def get_config(self):
        return self.get(self.CONFIG)

    def config_exists(self):
        return self.get_config().status == 200

    def current_version(self):
        reply = self.get_config()
        return reply.version if reply.status == 200 else None

    def put_config(self, body, **kw):
        headers, params = self._write_args(**kw)
        return self.put(self.CONFIG, body, headers=headers, params=params)

    def patch_config(self, body, **kw):
        headers, params = self._write_args(**kw)
        return self.patch(self.CONFIG, body, headers=headers, params=params)

    def delete_config(self, **kw):
        headers, params = self._write_args(**kw)
        return self.delete(self.CONFIG, headers=headers, params=params)

    def sync_config(self, body=None, prefer=None):
        headers = {"Prefer": prefer} if prefer else {}
        return self.post(self.CONFIG + "/sync", body=body, headers=headers)

    def drift(self):
        return self.get(self.CONFIG + "/drift")

    def drift_states(self):
        """{hostname: state} from the drift report, whatever key the list hides behind."""
        data = self.drift().data or {}
        leaves = data.get("leaves") or data.get("drift") or []
        return {leaf["hostname"]: leaf.get("state") for leaf in leaves}

    def operation(self, operation_id):
        return self.get("//operations/" + str(operation_id))

    # ----------------------------------------------------------------- tenants

    def tenants(self):
        """Every tenant of the fabric. `GET /tenants` answers 204 when there are none."""
        reply = self.get("/tenants")
        if reply.status != 200 or not isinstance(reply.data, dict):
            return []
        return reply.data.get("tenants") or []

    def tenant_names(self):
        return [t.get("name") or t.get("tenantName") for t in self.tenants()]

    def get_tenant(self, name):
        return self.get("/tenants/" + name)

    def tenant_detail(self, name):
        reply = self.get_tenant(name)
        data = reply.data if isinstance(reply.data, dict) else {}
        return data.get("tenant", data)

    def create_tenant(self, name, max_gpus=4, allocation_mode=None, **extra):
        body = {"tenantName": name, "maxGpusAllowed": max_gpus}
        if allocation_mode is not None:
            body["allocationMode"] = allocation_mode
        body.update(extra)
        return self.post("/tenants", body)

    def delete_tenant(self, name):
        return self.delete("/tenants/" + name)

    def set_allocation_mode(self, name, mode):
        return self.patch("/tenants/{}/allocation-mode".format(name), {"allocationMode": mode})

    def allocate(self, tenant, server_names, shared=False):
        if isinstance(server_names, str):
            server_names = [server_names]
        return self.patch("/tenants/" + tenant, {
            "operation": "ADD",
            "servers": [{"serverName": s, "shared": shared} for s in server_names]})

    def release(self, tenant, server_names, shared=False):
        if isinstance(server_names, str):
            server_names = [server_names]
        return self.patch("/tenants/" + tenant, {
            "operation": "DELETE",
            "servers": [{"serverName": s, "shared": shared} for s in server_names]})

    # ------------------------------------------------- per-GPU allocation (externally managed)

    # GFX-6881 moved the second allocation entry point under the 802.1X guard. `PATCH /tenants/{t}`
    # attaches a whole server and is the only entry point on an ONES-controlled fabric; on an
    # externally managed fabric that PATCH deliberately touches no east-west port, and the GPU
    # ports are placed one at a time here instead. `Dot1xTenantModeService.checkGpuAllocation`
    # refuses this call before anything is stored, so both entry points need the same coverage.
    #
    # The body is a `GpuStatusUpdate`: `suid` maps SU id -> server name -> {"gpus": [...]}, and
    # `gpuAction` is ADD or DELETE (`operation` is accepted as an alias, as on the PATCH).
    @staticmethod
    def gpu_body(allocations, action="ADD", su=0, **extra):
        """A `gpuAllocations` body.

            gpu_body({"host-1": ["gpu0", "gpu1"]})          # one SU
            gpu_body({0: {"host-1": ["gpu0"]}, 1: {...}})   # several SUs, keyed by SU id
        """
        by_su = allocations if all(isinstance(k, int) for k in allocations) else {su: allocations}
        body = {"suid": {str(suid): {name: {"gpus": list(gpus)}
                                     for name, gpus in servers.items()}
                         for suid, servers in by_su.items()},
                "gpuAction": action}
        body.update(extra)
        return body

    def gpu_allocations(self, tenant, allocations, action="ADD", su=0, prefer=None,
                        idempotency_key=None, **extra):
        headers = {}
        if prefer:
            headers["Prefer"] = prefer
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return self.post("/tenants/{}/gpuAllocations".format(tenant),
                         body=self.gpu_body(allocations, action=action, su=su, **extra),
                         headers=headers)

    def allocate_gpus(self, tenant, allocations, **kw):
        return self.gpu_allocations(tenant, allocations, action="ADD", **kw)

    def release_gpus(self, tenant, allocations, **kw):
        return self.gpu_allocations(tenant, allocations, action="DELETE", **kw)

    def release_all(self, tenant, server_names):
        """Releases each server in turn, ignoring the ones the tenant does not hold.

        There is no API that lists a tenant's servers, so cleanup walks the servers the test bed
        knows about. A release of a server the tenant never had is not an error worth stopping
        for; a real failure shows up as the tenant delete that follows.
        """
        for name in server_names:
            self.release(tenant, [name])

    # ----------------------------------------------------------------- sessions

    def sessions_reply(self, tenant=None, **filters):
        params = {k: v for k, v in filters.items() if v is not None}
        if tenant:
            return self.get("/tenants/{}/dot1x/sessions".format(tenant), params=params)
        return self.get("/dot1x/sessions", params=params)

    def sessions(self, tenant=None, **filters):
        reply = self.sessions_reply(tenant=tenant, **filters)
        data = reply.data if isinstance(reply.data, dict) else {}
        return data.get("sessions") or []

    def session_states(self, tenant=None, **filters):
        return [s.get("state") for s in self.sessions(tenant=tenant, **filters)]

    def all_bound(self, tenant=None, expected_count=None, **filters):
        """True when every session is `bound` in the VRF ONES expects — and there is at least one."""
        rows = self.sessions(tenant=tenant, **filters)
        if not rows or (expected_count is not None and len(rows) != expected_count):
            return False
        return all(r.get("state") == "bound" and r.get("actualVrf") == r.get("expectedVrf")
                   for r in rows)

    def reauthenticate(self, tenant, ports=None, force=False, body=None):
        params = {"force": "true"} if force else None
        if body is None and ports is not None:
            body = {"ports": ports}
        return self.post("/tenants/{}/dot1x/reauthenticate".format(tenant), body=body,
                         params=params)

    # ----------------------------------------------------------------- RADIUS export

    def radius_export(self, fmt=None, if_none_match=None):
        params = {"format": fmt} if fmt else None
        headers = {"If-None-Match": if_none_match} if if_none_match else None
        return self.get("/dot1x/radius-export", params=params, headers=headers)

    def port_mappings(self):
        data = self.radius_export().data or {}
        return data.get("portMappings") or []


def token_from_environment(variable="ONES_TOKEN", file_variable="ONES_TOKEN_FILE"):
    """The bearer token, from the variable itself or from the file it names."""
    token = os.environ.get(variable, "").strip()
    if token:
        return token
    path = os.environ.get(file_variable, "").strip()
    if path and os.path.exists(path):
        with open(path) as handle:
            return handle.read().strip()
    return ""
