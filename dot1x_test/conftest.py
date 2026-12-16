"""Fixtures, markers and cleanup for the 802.1X end-to-end suite.

Rules this file enforces, from testplan 2.3:

  * every test cleans up through `clean_fabric`, also when it fails;
  * cleanup releases servers before deleting tenants (`409 GPUS_ALLOCATED` otherwise), deletes
    the configuration last, and then empties the RADIUS rules by hand, because once the
    configuration is gone the export answers 404 and the sync script will not do it;
  * the final check compares **802.1X lines**, not whole configurations: a tenant lifecycle
    leaves three `nv set vrf default router bgp ... state disabled` lines per leaf behind, from
    the pre-existing static tenant path.
"""

import os
import time

import pytest
import yaml

from lib.host import Host
from lib.leaf import Leaf
from lib.ones import Ones, token_from_environment
from lib.radius import Radius, script_path
from lib.ssh import LocalRunner, SshRunner
from lib.wait import wait_until

HERE = os.path.dirname(os.path.abspath(__file__))
TESTBED_FILE = os.environ.get("DOT1X_TESTBED", os.path.join(HERE, "testbed.yaml"))

# Test tenants all start with this prefix so that cleanup can find them. The name must match
# ^[A-Za-z][A-Za-z0-9_-]{0,11}$, which leaves room for a short suffix and no more.
PREFIX = "t1x"
RED = PREFIX + "red"
BLUE = PREFIX + "blue"
GREEN = PREFIX + "green"
STATIC = PREFIX + "stat"

# Measured on a four-leaf fabric; see testplan 2.3.
APPLY_TIMEOUT = 60
ALLOCATE_TIMEOUT = 180
BIND_TIMEOUT = 90
REAUTH_TIMEOUT = 60
# A session only ends once the leaf has retried authentication and given up, so this budget has
# to cover a whole reauthentication interval plus the leaf noticing — longer than a fresh bind.
SESSION_END_TIMEOUT = 240


# --------------------------------------------------------------------------- options


def pytest_addoption(parser):
    parser.addoption("--run-hardware", action="store_true",
                     help="also run the cases that are only meaningful on hardware")
    parser.addoption("--run-manual", action="store_true",
                     help="also run the cases that need a person")


def _load_testbed():
    if not os.path.exists(TESTBED_FILE):
        return {}
    with open(TESTBED_FILE) as handle:
        return yaml.safe_load(handle) or {}


# Cases that assume the whole-server `PATCH /tenants/{t}` puts the tenant on the east-west rail
# ports. On an externally managed fabric it deliberately does not: ServiceProvider takes the
# `!isParticularGpuScope && isOnesControlled == false` branch and logs "Skipping East Network
# Leafs - externally managed fabric; the per-GPU API owns the E-W side". The GPU ports are
# placed by `POST /tenants/{t}/gpuAllocations` instead (E2E-2J..2L cover that).
#
# These describe an ONES-controlled fabric, so on such a bed they are SKIPPED, not relaxed:
# weakening the assertions would make them pass everywhere and test nothing anywhere.
WHOLE_SERVER_EW_CASES = (
    "test_e2e_20_", "test_e2e_21_", "test_e2e_22_", "test_e2e_29_",
    "test_e2e_2a_", "test_e2e_2c_", "test_e2e_2e_", "test_e2e_2g_",
    # The export, and so its ETag, is built from allocated dynamic ports; the whole-server
    # allocate creates none here, so the ETag correctly does not move.
    "test_e2e_92_",
    "test_e2e_130_",
)

EW_SKIP_REASON = ("this bed is externally managed: the whole-server PATCH configures no"
                  " east-west port, so this case describes a fabric that is not under test."
                  " The per-GPU path is covered by E2E-2J..2L")


def pytest_collection_modifyitems(config, items):
    bed = _load_testbed()
    servers = bed.get("servers") or {}
    external = bool(bed.get("externally_managed"))
    skip_hardware = pytest.mark.skip(reason="needs hardware; pass --run-hardware")
    skip_manual = pytest.mark.skip(reason="needs a person; pass --run-manual")
    skip_three = pytest.mark.skip(
        reason="needs a third server, so a static and a dynamic tenant can be bound at once")
    skip_ew = pytest.mark.skip(reason=EW_SKIP_REASON)
    for item in items:
        if external and (item.name.startswith(WHOLE_SERVER_EW_CASES)
                         # Everything downstream of a bound session: nothing binds when no port
                         # ever gets 802.1X.
                         or "bound_tenant" in getattr(item, "fixturenames", ())):
            item.add_marker(skip_ew)
        if "hardware" in item.keywords and not config.getoption("--run-hardware"):
            item.add_marker(skip_hardware)
        if "manual" in item.keywords and not config.getoption("--run-manual"):
            item.add_marker(skip_manual)
        if "needs_three_servers" in item.keywords and len(servers) < 3:
            item.add_marker(skip_three)


# --------------------------------------------------------------------------- the bed


@pytest.fixture(scope="session")
def testbed():
    bed = _load_testbed()
    if not bed:
        pytest.skip("no testbed.yaml: copy testbed.yaml.example and edit it")
    for key in ("fabric", "leaves", "servers", "radius"):
        assert bed.get(key), "testbed.yaml has no '{}'".format(key)
    return bed


@pytest.fixture(scope="session")
def fabric(testbed):
    return testbed["fabric"]


@pytest.fixture(scope="session")
def leaf_names(testbed):
    """The hostnames of every east-west leaf, in testbed order."""
    return [leaf["hostname"] for leaf in testbed["leaves"]]


@pytest.fixture(scope="session")
def gpus_per_server(testbed):
    """From NodeType.java: hgx_32 and hgx_64 are 8, gb200 and gb300 are 4."""
    return int(testbed.get("gpus_per_server", 4))


@pytest.fixture(scope="session")
def tenant_gpus(testbed):
    """A cap big enough for every server of the bed in one tenant.

    `maxGpusAllowed` is checked at create time against the fabric's distinct servers times the
    node type's GPU count, and it also limits what the tenant may hold — so a tenant that is
    meant to take two servers needs both servers' worth.
    """
    per_server = int(testbed.get("gpus_per_server", 4))
    return per_server * len(testbed.get("servers") or {})


@pytest.fixture(scope="session")
def optional(testbed):
    return testbed.get("optional") or {}


# --------------------------------------------------------------------------- clients


def _token_lifetime_left(token):
    """Seconds until the bearer token expires, or None when it carries no `exp`."""
    import base64, json
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0) - time.time()
    except Exception:
        return None


# A full run is hours long. A token minted for 24 h therefore expires *during* it, and every
# call after that moment answers 401 — which surfaces as dozens of "expected 201, got 401"
# setup errors spread across every module, looking exactly like a broken fabric. Measured
# 2026-12-16: a 24 h token expired 104 tests in and produced 45 errors and 1 failure, none of
# them real. Refuse up front instead.
MIN_TOKEN_LIFETIME = 4 * 3600


@pytest.fixture(scope="session")
def ones(testbed):
    url = os.environ.get("ONES_URL")
    token = token_from_environment()
    if not url or not token:
        pytest.skip("set ONES_URL and ONES_TOKEN (or ONES_TOKEN_FILE); see lab.env.example")
    left = _token_lifetime_left(token)
    if left is not None and left < MIN_TOKEN_LIFETIME:
        pytest.exit(
            "the ONES token expires in {:.1f} h, which is less than one run: mint a fresh one "
            "before starting (see README). Every call would answer 401 partway through and the "
            "run would read as dozens of unrelated failures.".format(max(left, 0) / 3600),
            returncode=3)
    client = Ones(url, token, testbed["fabric"])
    probe = client.get_config()
    if probe.status == 401:
        pytest.exit("the ONES token is not accepted (401). Mint a fresh one.", returncode=3)
    return client


@pytest.fixture(scope="session")
def ones_readonly(testbed):
    token = os.environ.get("ONES_TOKEN_READONLY", "").strip()
    if not token:
        pytest.skip("set ONES_TOKEN_READONLY to a token with fabric.read only")
    return Ones(os.environ["ONES_URL"], token, testbed["fabric"])


@pytest.fixture(scope="session")
def ones_bad_token(testbed):
    return Ones(os.environ["ONES_URL"], "not.a.token", testbed["fabric"])


@pytest.fixture(scope="session")
def leaves(testbed):
    """{hostname: Leaf} for every east-west leaf."""
    user = os.environ.get("LEAF_USER", "cumulus")
    password = os.environ.get("LEAF_PASSWORD")
    if not password:
        pytest.skip("set LEAF_PASSWORD")
    return {entry["hostname"]: Leaf(entry["hostname"], entry["mgmt"], user, password)
            for entry in testbed["leaves"]}


@pytest.fixture(scope="session")
def leaf(leaves):
    """Factory: `leaf("leaf-p0-su00-r0")`."""
    def pick(hostname):
        assert hostname in leaves, "no leaf {} in testbed.yaml".format(hostname)
        return leaves[hostname]
    return pick


@pytest.fixture(scope="session")
def servers(testbed):
    """{key: Host} for S1, S2 and, when the bed has one, S3."""
    user = os.environ.get("HOST_USER", "ubuntu")
    password = os.environ.get("HOST_PASSWORD")
    if not password:
        pytest.skip("set HOST_PASSWORD")
    built = {}
    for key, entry in testbed["servers"].items():
        built[key] = Host(entry["name"], entry["ssh"], user, password, entry["rails"])
    return built


@pytest.fixture(scope="session")
def server(servers):
    """Factory: `server("S1")`, or `server(host_name)` by the name ONES knows."""
    by_name = {host.name: host for host in servers.values()}

    def pick(key):
        if key in servers:
            return servers[key]
        assert key in by_name, "no server {} in testbed.yaml".format(key)
        return by_name[key]
    return pick


@pytest.fixture(scope="session")
def server_names(servers):
    return [host.name for host in servers.values()]


@pytest.fixture(scope="session")
def radius(testbed):
    entry = testbed["radius"]
    raddb = os.environ.get("RADDB_DIR", "")
    output_dir = os.environ.get("RADIUS_OUTPUT_DIR") or (
        os.path.join(raddb, "ones-dot1x") if raddb else "")
    identity = os.environ.get("DOT1X_IDENTITY")
    if not output_dir or not identity:
        pytest.skip("set RADDB_DIR (or RADIUS_OUTPUT_DIR) and DOT1X_IDENTITY")
    if entry.get("ssh"):
        runner = SshRunner(entry["ssh"], os.environ.get("HOST_USER", "ubuntu"),
                           os.environ.get("HOST_PASSWORD"))
    else:
        runner = LocalRunner()
    return Radius(
        runner=runner,
        script=os.environ.get("DOT1X_SYNC_SCRIPT", script_path()),
        ones_url=os.environ["ONES_URL"],
        fabric=testbed["fabric"],
        output_dir=output_dir,
        identity=identity,
        restart_command=os.environ.get("RADIUS_RESTART_CMD"),
        stop_command=os.environ.get("RADIUS_STOP_CMD"),
        start_command=os.environ.get("RADIUS_START_CMD"),
        token_file=os.environ.get("ONES_TOKEN_FILE"),
        rules_file=entry.get("rules_file"))


@pytest.fixture(scope="session")
def shared_secret():
    secret = os.environ.get("DOT1X_SHARED_SECRET")
    if not secret:
        pytest.skip("set DOT1X_SHARED_SECRET")
    return secret


# --------------------------------------------------------------------------- bodies


@pytest.fixture
def config_body(testbed, shared_secret):
    """A valid `PUT` body, with any field overridden.

        config_body()                       # defaults
        config_body(scope="perTenant")      # a retired field, to assert it is refused
        config_body(radiusServer={"address": "1.2.3.4"})   # merged, secret kept
    """
    def build(**overrides):
        body = {"radiusServer": {"address": testbed["radius"]["address"],
                                 "sharedSecret": shared_secret}}
        radius_overrides = overrides.pop("radiusServer", None)
        body.update(overrides)
        if radius_overrides is not None:
            body["radiusServer"] = dict(body["radiusServer"], **radius_overrides)
        return body
    return build


# --------------------------------------------------------------------------- cleanup


# While a job runs, every write is refused with OPERATION_IN_PROGRESS — including the delete
# that cleanup depends on. These are the states that mean one is still running.
BUSY_STATES = ("pending", "applying", "deleting")


def wait_until_idle(ones, timeout=240):
    """Waits for any job holding the fabric to finish. True when nothing is running."""
    def idle():
        reply = ones.get_config()
        if reply.status != 200:
            return True                      # no configuration, so no job of ours
        return (reply.data.get("status") or {}).get("state") not in BUSY_STATES
    return wait_until(idle, timeout=timeout, interval=3)


def force_clear_dot1x(leaves):
    """Clear 802.1X on the switches themselves. Returns the leaves still dirty afterwards.

    The API path (`DELETE /dot1x/config`) is the right way to undo a configuration, but it
    cannot be relied on as the *last* word: a write that half-applied — one leaf's NVUE briefly
    refusing connections is enough — leaves FM and the switches disagreeing, and the delete then
    fails too. Without a backstop one transient hiccup leaves the fabric dirty, every following
    test fails its `clean_fabric` precondition, and a 40-case run reports one lab flake as forty
    product defects. This is that backstop: it talks to the switch directly, so it works whatever
    FM thinks the state is.
    """
    still_dirty = {}
    for hostname, leaf in leaves.items():
        try:
            if not leaf.dot1x_lines():
                continue
            # Ports first, staged, then the system stanza, then ONE apply for the lot: an apply
            # per port is four NVUE revisions per leaf and minutes of wall clock.
            #
            # The apply must be its own command. `nv_unset(apply_now=True)` joins them with
            # `&&`, and `nv unset system dot1x` exits non-zero when there is nothing to unset —
            # the apply is then skipped and the staged port unsets stay PENDING on the switch
            # for ever. FM's next write to that leaf collides with the stuck pending revision
            # and fails with a 500 that rolls back to an internal `rev_N_apply_1__start`
            # marker, which is not a revision it can roll back to. Measured on leaf-su00-r3,
            # 2026-12-16: one skipped apply left rev 1302 pending and broke every later write.
            for port in sorted(leaf.dot1x_port_set()):
                leaf.nv_unset("interface {} dot1x".format(port), apply_now=False)
            leaf.nv_unset("system dot1x", apply_now=False)
            leaf.ssh.run("nv config apply -y --assume-yes", timeout=180)
            left = leaf.dot1x_lines()
            if left:
                still_dirty[hostname] = left
        except Exception as problem:                 # unreachable leaf, SSH timeout, ...
            still_dirty[hostname] = ["<could not be cleared: {}>".format(problem)]
    return still_dirty


def _force_empty_fabric(ones, leaves):
    """Brings the fabric back to 'no configuration, no test tenants' the hard way.

    Returns a description of what could not be cleaned, or None when the fabric is empty.
    """
    wait_until_idle(ones)
    if ones.config_exists():
        # A second delete after the fabric has gone idle clears the common case: the first one
        # raced a job that was still finishing.
        ones.delete_config(if_match="*")
        wait_until_idle(ones)
    left = force_clear_dot1x(leaves)
    if ones.config_exists():
        return "FM still holds a configuration: {}".format(ones.get_config())
    if left:
        return "802.1X still on the leaves: {}".format(left)
    return None


def _cleanup(ones, radius, server_names, leaves, per_gpu=None):
    # A test that started an asynchronous job hands the fabric over with that job still
    # running. Waiting here is what keeps its cleanup — and the next test — from failing on a
    # refusal that has nothing to do with either of them.
    wait_until_idle(ones)
    for name in ones.tenant_names():
        if name and name.startswith(PREFIX):
            # On an externally managed fabric the whole-server PATCH below does NOT give a GPU
            # back: ownership there is per GPU, written by `POST /tenants/{t}/gpuAllocations`.
            # A tenant still holding one cannot be deleted, which then refuses the configuration
            # delete with DYNAMIC_TENANTS_EXIST and leaves 802.1X on the leaves — the whole
            # fabric is handed to the next test dirty.
            #
            # There is no API that lists a tenant's logical GPUs, so the range is swept blind —
            # but ONE AT A TIME. The per-GPU release validates every GPU in the request before
            # it mutates anything, so a batch naming one GPU the tenant does not own is refused
            # whole (409 GPU_NOT_ALLOCATED) and releases nothing, including the ones it does
            # own. Measured on hgx14: releasing G0-G7 while only G0 was held freed nothing.
            if per_gpu:
                for server_name in server_names:
                    for gpu in per_gpu["gpus"]:
                        ones.release_gpus(name, {server_name: [gpu]}, su=per_gpu["su"])
            ones.release_all(name, server_names)
            ones.delete_tenant(name)
    if ones.config_exists():
        reply = ones.delete_config(if_match="*")
        if reply.code == "OPERATION_IN_PROGRESS":
            wait_until_idle(ones)
            ones.delete_config(if_match="*")
    # restart=True matters: FreeRADIUS only re-reads its rules on a restart, never on a reload.
    # Emptying the file without restarting leaves the previous test's rule live in memory, so the
    # next test's host authenticates the moment its port gets 802.1X — before that test has synced
    # any rule. E2E-21 ("no rule authenticates nobody") and E2E-22 ("not bound before the sync")
    # then fail on correct product behaviour.
    radius.clear(restart=True)


@pytest.fixture
def per_gpu_cleanup(testbed, gpus_per_server):
    """How to hand GPUs back on a bed where ownership is per GPU, else None.

    Logical names are G0..G{n-1} (ServiceProvider resolves them to gpu_port values), so the
    range is derivable from the node type alone.
    """
    if not testbed.get("externally_managed"):
        return None
    su = ((testbed.get("optional") or {}).get("external_gpus") or {}).get("su", 0)
    return {"su": su, "gpus": ["G{}".format(i) for i in range(gpus_per_server)]}


@pytest.fixture
def clean_fabric(ones, radius, server_names, leaves, per_gpu_cleanup):
    """An empty fabric before the test, and an empty fabric after it — pass or fail."""
    _cleanup(ones, radius, server_names, leaves, per_gpu_cleanup)
    # Fail here, not in the test. But try to RECOVER first: an earlier case that could not hand
    # the fabric back used to end the run — every later test failed this same precondition and
    # one lab hiccup was reported as dozens of product defects. The force path talks to the
    # switches directly, so it repairs exactly that situation.
    if ones.get_config().status != 404:
        problem = _force_empty_fabric(ones, leaves)
        assert problem is None, (
            "the fabric was not empty at the start of this test and could not be forced "
            "clean:\n{}".format(problem))
    yield
    _cleanup(ones, radius, server_names, leaves, per_gpu_cleanup)

    # The leaves are eventually consistent with the API: `DELETE /dot1x/config` answers as soon
    # as FM has dropped its own record, and the NVUE revision that clears `system dot1x` lands a
    # little later — several minutes later on a loaded bed. Reading once here reported leaves as
    # dirty that were merely slow, so poll instead and only fail if they never converge.
    left = {}

    def leaves_are_clean():
        left.clear()
        for hostname, leaf in leaves.items():
            lines = leaf.dot1x_lines()
            if lines:
                left[hostname] = lines
        return not left

    if not wait_until(leaves_are_clean, timeout=240, interval=10):
        # Converging slowly is normal; never converging means FM and the switches disagree.
        # Clear them directly so the NEXT test starts clean, then report what happened here —
        # this test still fails, but it no longer takes the rest of the run down with it.
        residue = dict(left)
        stubborn = force_clear_dot1x(leaves)
        assert False, (
            "802.1X still on the leaves 240 s after cleanup: {}\n"
            "forced clear {}".format(
                residue,
                "left: {}".format(stubborn) if stubborn else "succeeded, the fabric is clean "
                                                             "for the next test"))


@pytest.fixture
def no_config(ones, radius, server_names, leaves, per_gpu_cleanup):
    """An empty fabric, without the per-leaf check at the end.

    For the validation cases (testplan 3.1), which contact no switch: reading four leaves over
    SSH after each of twenty tests that never touched one is a minute of nothing.
    """
    _cleanup(ones, radius, server_names, leaves, per_gpu_cleanup)
    yield
    _cleanup(ones, radius, server_names, leaves, per_gpu_cleanup)


@pytest.fixture
def per_tenant_config(clean_fabric, ones, config_body):
    """An applied per-tenant configuration."""
    reply = ones.put_config(config_body()).expect(201)
    status = reply.config["status"]
    assert status["state"] == "applied", reply
    assert status["leavesApplied"] == status["leavesTotal"], reply
    return reply


@pytest.fixture
def dynamic_tenant(per_tenant_config, ones, tenant_gpus):
    """Per-tenant scope plus one dynamic tenant, with nothing allocated to it yet."""
    ones.create_tenant(RED, max_gpus=tenant_gpus, allocation_mode="dynamic").expect(201)
    return RED


class BoundTenant:
    """A dynamic tenant with one server allocated and every rail authenticated."""

    def __init__(self, tenant, host):
        self.tenant = tenant
        self.host = host
        self.rails = host.rails

    @property
    def vrf(self):
        return "Vrf" + self.tenant


def _bind(ones, radius, tenant, host):
    ones.allocate(tenant, [host.name]).expect(200)
    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=tenant, expected_count=len(host.rails)),
                      timeout=BIND_TIMEOUT), \
        "sessions of {} never all reached bound: {}".format(tenant, ones.sessions(tenant=tenant))
    return BoundTenant(tenant, host)


@pytest.fixture
def bound_tenant(dynamic_tenant, ones, radius, server):
    """Per-tenant scope, tenant `t1xred`, S1 allocated, every rail `bound`."""
    return _bind(ones, radius, dynamic_tenant, server("S1"))


# --------------------------------------------------------------------------- helpers


@pytest.fixture
def expect_applied(ones):
    """Asserts a write reached every leaf; returns the config for further checks."""
    def check(reply, state="applied"):
        config = reply.config
        assert config["status"]["state"] == state, reply
        return config
    return check
