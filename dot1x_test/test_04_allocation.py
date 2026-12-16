"""Testplan 3.4 — allocation and release (E2E-20 … E2E-2L).

The heart of the feature: what happens on a leaf when a server joins or leaves a dynamic tenant.

Two things these tests are careful about, both learned on a deployed fabric:

  * A rail port carries a Day-0 point-to-point underlay address in the **default** VRF. The
    feature neither adds nor removes it, so after a release the host still pings that `/31`.
    What must stop working is the **tenant** gateway, and that is what is asserted.
  * With a leaf unreachable, a generic pre-flight (a configuration backup from every leaf) stops
    an allocation or a release before anything is pushed. "No leaf changed" is therefore the
    honest assertion for E2E-2C, not "the dot1x path rolled back".
"""

import concurrent.futures

import pytest

from conftest import ALLOCATE_TIMEOUT, BIND_TIMEOUT, BLUE, RED, STATIC
from lib.leaf import Outage
from lib.ones import Ones
from lib.wait import wait_until


def vrf_of(tenant):
    return "Vrf" + tenant


def leaf_snapshot(leaves):
    return {name: (leaf.dot1x_lines(), sorted(leaf.vrfs())) for name, leaf in leaves.items()}


# --------------------------------------------------------------------------- allocation


@pytest.mark.smoke
def test_e2e_20_allocate_to_a_dynamic_tenant(ones, dynamic_tenant, radius, leaf, server, leaves):
    """E2E-20 — the ports get 802.1X and no VRF, the leaves get the tenant VRF, hosts bind."""
    s1 = server("S1")
    ones.allocate(dynamic_tenant, [s1.name]).expect(200)

    for rail in s1.rails:
        item = leaf(rail["leaf"])
        port = item.port_dot1x(rail["port"])
        assert port.get("eap") == "enabled", "{}: {}".format(rail, port)
        assert port.get("host-mode") == "multi-host", port
        assert port.get("mba") == "disabled", port
        assert item.port_vrf(rail["port"]) is None, "a dynamic port must not have a VRF"
        assert item.has_vrf(vrf_of(dynamic_tenant)), \
            "{} has no {}".format(rail["leaf"], vrf_of(dynamic_tenant))

    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=dynamic_tenant, expected_count=len(s1.rails)),
                      timeout=BIND_TIMEOUT), ones.sessions(tenant=dynamic_tenant)

    for rail in s1.rails:
        assert s1.ping(rail["gateway"], rail["dev"]), \
            "{} cannot reach its gateway through {}".format(s1.name, rail["dev"])


def test_e2e_21_before_radius_has_the_rule(ones, dynamic_tenant, server):
    """E2E-21 — an allocated port with no RADIUS rule authenticates nobody."""
    s1 = server("S1")
    ones.allocate(dynamic_tenant, [s1.name]).expect(200)

    states = set(ones.session_states(tenant=dynamic_tenant))
    assert states, "no sessions are reported for an allocated tenant"
    assert states <= {"rejected", "awaiting_authentication"}, states

    rail = s1.rails[0]
    assert s1.cannot_ping(rail["gateway"], rail["dev"]), "the port is open without a rule"


def test_e2e_22_binds_without_host_action(ones, dynamic_tenant, radius, server):
    """E2E-22 — syncing RADIUS is enough; nobody touches the host or the leaf."""
    s1 = server("S1")
    ones.allocate(dynamic_tenant, [s1.name]).expect(200)
    assert not ones.all_bound(tenant=dynamic_tenant), "bound before RADIUS knew the rule"

    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=dynamic_tenant, expected_count=len(s1.rails)),
                      timeout=BIND_TIMEOUT), ones.sessions(tenant=dynamic_tenant)


def test_e2e_23_static_and_dynamic_on_one_leaf(ones, bound_tenant, radius, server, leaf,
                                               gpus_per_server):
    """E2E-23 — a static tenant on the same leaves does not disturb a bound dynamic one."""
    s2 = server("S2")
    ones.create_tenant(STATIC, max_gpus=gpus_per_server, allocation_mode="static").expect(201)

    rail = bound_tenant.rails[0]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        # A ping that runs across the whole allocation: the bound tenant must not lose a packet.
        ping = pool.submit(bound_tenant.host.ping_loss, rail["gateway"], rail["dev"],
                           60, ALLOCATE_TIMEOUT)
        ones.allocate(STATIC, [s2.name]).expect(200)
        loss = ping.result()

    assert loss == 0.0, "the dynamic tenant lost {}% of its traffic during the allocation".format(
        loss)
    assert ones.all_bound(tenant=bound_tenant.tenant), ones.sessions(tenant=bound_tenant.tenant)

    for rail in s2.rails:
        item = leaf(rail["leaf"])
        assert item.port_vrf(rail["port"]) == vrf_of(STATIC), \
            "a static port keeps its VRF: {}".format(rail)
        assert not item.port_has_dot1x(rail["port"]), "a static port has no 802.1X: {}".format(rail)
        assert s2.ping(rail["gateway"], rail["dev"]), rail


@pytest.mark.needs_three_servers
def test_e2e_23b_two_dynamic_servers_beside_a_static_tenant(ones, bound_tenant, radius, server,
                                                            leaf, gpus_per_server):
    """E2E-23 — the three-server shape: a dynamic tenant holding two servers, and a static one."""
    s2, s3 = server("S2"), server("S3")
    ones.allocate(bound_tenant.tenant, [s2.name]).expect(200)
    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant), timeout=BIND_TIMEOUT)

    ones.create_tenant(STATIC, max_gpus=gpus_per_server, allocation_mode="static").expect(201)
    ones.allocate(STATIC, [s3.name]).expect(200)

    assert ones.all_bound(tenant=bound_tenant.tenant), ones.sessions(tenant=bound_tenant.tenant)
    for rail in s3.rails:
        assert not leaf(rail["leaf"]).port_has_dot1x(rail["port"]), rail


@pytest.mark.manual
def test_e2e_24_static_tenant_is_unchanged(ones, clean_fabric, server, leaves):
    """E2E-24 — a static allocation on a fabric with no 802.1X must look exactly as it did.

    Manual: the comparison is against a run on a build from before the feature, which no
    automated bed has. The snapshot below is what to diff.
    """
    ones.create_tenant(STATIC, max_gpus=4, allocation_mode="static").expect(201)
    ones.allocate(STATIC, [server("S1").name]).expect(200)
    snapshot = {name: leaf.config_lines() for name, leaf in leaves.items()}
    assert snapshot, "nothing to compare"


# --------------------------------------------------------------------------- release


def test_e2e_25_partial_release_keeps_the_vrf(ones, bound_tenant, radius, server, leaf, leaves):
    """E2E-25 — releasing one server of two leaves the other bound and the VRF in place."""
    s1, s2 = bound_tenant.host, server("S2")
    ones.allocate(bound_tenant.tenant, [s2.name]).expect(200)
    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(s1.rails) + len(s2.rails)),
                      timeout=BIND_TIMEOUT), ones.sessions(tenant=bound_tenant.tenant)

    rail = s1.rails[0]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        ping = pool.submit(s1.ping_loss, rail["gateway"], rail["dev"], 40, ALLOCATE_TIMEOUT)
        ones.release(bound_tenant.tenant, [s2.name]).expect(200)
        loss = ping.result()
    assert loss == 0.0, "the retained server lost {}% during the release".format(loss)

    for released in s2.rails:
        item = leaf(released["leaf"])
        assert not item.port_has_dot1x(released["port"]), "802.1X left on a released port"
        assert item.has_vrf(vrf_of(bound_tenant.tenant)), \
            "the tenant VRF went away although a port of it is still allocated"

    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(s1.rails)), timeout=BIND_TIMEOUT)
    assert {row["serverName"] for row in ones.sessions(tenant=bound_tenant.tenant)} == {s1.name}


def test_e2e_26_last_release_removes_the_vrf(ones, bound_tenant, radius, leaf, leaves):
    """E2E-26 — the last port of a tenant takes the VRF with it.

    The host can still reach its own `/31` link address afterwards: the port is back in the
    default VRF, where that Day-0 address terminates on the leaf. What must be gone is the
    tenant: its VRF, its sessions and its mappings.
    """
    tenant, s1 = bound_tenant.tenant, bound_tenant.host
    ones.release(tenant, [s1.name]).expect(200)

    for rail in s1.rails:
        item = leaf(rail["leaf"])
        assert not item.has_vrf(vrf_of(tenant)), "{} still has {}".format(rail["leaf"],
                                                                         vrf_of(tenant))
        assert item.port_vrf(rail["port"]) != vrf_of(tenant), rail

    assert ones.sessions(tenant=tenant) == [], ones.sessions(tenant=tenant)
    assert ones.port_mappings() == [], ones.port_mappings()

    # The honest data-plane check. The rail's own `/31` answers again once the port is back in
    # the default VRF, so it proves nothing here; crossing to the same server's rail on the
    # other leaf of the same spine plane only ever happens inside the tenant VRF.
    # Only on a bed where some address is reachable *solely* inside the tenant VRF. On a
    # rail-optimised fabric the other plane's leaf is such an address. Where every leaf uplinks
    # to every spine, the default-VRF underlay already carries every /31 — host-to-host
    # included — so after the port returns to the default VRF it can still reach everything,
    # and the probe would pass whether or not the tenant was really gone. The control-plane
    # assertions above are the substance of this case; this is the data-plane confirmation
    # where the bed can give one.
    rail = s1.rails[0]
    target = rail.get("tenant_target")
    if not target:
        pytest.skip("testbed.yaml gives no tenant_target for {} {}: this fabric has no address "
                    "reachable only inside a tenant VRF".format(s1.name, rail["dev"]))
    assert wait_until(lambda: s1.cannot_ping(target, rail["dev"]), timeout=60), \
        "{} is still reachable through {}: the tenant VRF is still carrying traffic".format(
            target, rail["dev"])


def test_e2e_27_released_port_is_open_again(ones, bound_tenant, leaf):
    """E2E-27 — under per-tenant scope a released port goes back to what it was."""
    s1 = bound_tenant.host
    ones.release(bound_tenant.tenant, [s1.name]).expect(200)
    for rail in s1.rails:
        item = leaf(rail["leaf"])
        assert item.port_dot1x(rail["port"]) == {}, \
            "the port still has 802.1X: {}".format(item.port_dot1x(rail["port"]))
        assert not item.port_authorized(rail["port"])


def test_e2e_28_reallocate_to_another_tenant(ones, bound_tenant, radius, gpus_per_server):
    """E2E-28 — a released server joins another dynamic tenant and binds into its VRF."""
    s1 = bound_tenant.host
    ones.release(bound_tenant.tenant, [s1.name]).expect(200)

    ones.create_tenant(BLUE, max_gpus=gpus_per_server, allocation_mode="dynamic").expect(201)
    ones.allocate(BLUE, [s1.name]).expect(200)
    radius.apply()

    assert wait_until(lambda: ones.all_bound(tenant=BLUE, expected_count=len(s1.rails)),
                      timeout=BIND_TIMEOUT), ones.sessions(tenant=BLUE)
    assert {row["actualVrf"] for row in ones.sessions(tenant=BLUE)} == {vrf_of(BLUE)}


# --------------------------------------------------------------------------- refusals


@pytest.mark.leaf_outage
def test_e2e_29_allocation_refused_while_not_applied(ones, dynamic_tenant, leaf, leaf_names,
                                                     server, leaves):
    """E2E-29 — a configuration that is not on every leaf refuses allocations.

    The tenant is created while the fabric is healthy — a dynamic tenant cannot be created once
    the state has slipped — and only then is a leaf taken away and the state driven to
    `partially_applied` by a sync that cannot reach it.
    """
    s1 = server("S1")
    target = leaf_names[-1]
    reachable = {name: item for name, item in leaves.items() if name != target}

    with Outage(leaf(target)):
        ones.sync_config(body={"onFailure": "continue"})
        state = ones.get_config().data["status"]["state"]
        assert state != "applied", "the state stayed {} with a leaf unreachable".format(state)

        before = leaf_snapshot(reachable)
        reply = ones.allocate(dynamic_tenant, [s1.name])
        assert reply.status == 409 and reply.code == "DOT1X_NOT_APPLIED", reply
        assert leaf_snapshot(reachable) == before, "a refused allocation changed a leaf"


def test_e2e_2a_shared_server_refused(ones, dynamic_tenant, server, leaf):
    """E2E-2A — a dynamic port has one tenant, so a shared server cannot join.

    Scoped to the whole-server attach on an ONES-controlled fabric, which is this bed: the attach
    claims every east-west port of the server, so sharing it would give one port to several
    tenants. GFX-6881 limited the check to exactly that case — on the per-GPU path a shared
    server is legitimate (E2E-2L).
    """
    s1 = server("S1")
    ones.allocate(dynamic_tenant, [s1.name], shared=True) \
        .expect(409, "SHARED_SERVER_NOT_SUPPORTED")
    for rail in s1.rails:
        assert not leaf(rail["leaf"]).port_has_dot1x(rail["port"]), rail


def test_e2e_2b_allocation_during_a_job(ones, dynamic_tenant, radius, server):
    """E2E-2B — an allocation started during a job either waits or is refused, never both.

    Both outcomes are allowed by the design; what must never happen is a half-configured fabric.
    """
    s1 = server("S1")
    ones.patch_config({"reauthenticationInterval": 120}, if_match="*", acknowledge=True,
                      prefer="respond-async").expect(202)
    reply = ones.allocate(dynamic_tenant, [s1.name])

    if reply.status == 409:
        assert reply.code == "OPERATION_IN_PROGRESS", reply
        return

    assert reply.status == 200, reply
    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=dynamic_tenant,
                                             expected_count=len(s1.rails)),
                      timeout=BIND_TIMEOUT), \
        "the allocation was accepted but the fabric did not converge: {}".format(
            ones.sessions(tenant=dynamic_tenant))


@pytest.mark.leaf_outage
def test_e2e_2c_failed_allocation_leaves_nothing_behind(ones, dynamic_tenant, leaf, leaf_names,
                                                        server, leaves):
    """E2E-2C — an allocation that cannot reach a leaf changes no leaf at all.

    The pre-flight backup stops the operation before anything is pushed, so this proves "nothing
    changed" rather than "the 802.1X path rolled back".
    """
    s1 = server("S1")
    target = leaf_names[-1]
    reachable = {name: item for name, item in leaves.items() if name != target}
    before = leaf_snapshot(reachable)

    with Outage(leaf(target)):
        reply = ones.allocate(dynamic_tenant, [s1.name])
        assert reply.status >= 400, "the allocation succeeded with a leaf unreachable:\n{}".format(
            reply)

    assert leaf_snapshot(reachable) == before, "a failed allocation changed a leaf"
    assert ones.port_mappings() == [], ones.port_mappings()


@pytest.mark.leaf_outage
def test_e2e_2d_release_with_a_leaf_unreachable(ones, bound_tenant, leaf, leaf_names):
    """E2E-2D — nothing in the 802.1X path refuses a release while a leaf is down.

    The release may still be refused: the generic multi-tenancy pre-flight wants a configuration
    backup from every leaf, for an ADD and a DELETE alike. That is not an 802.1X check, and this
    case asserts only that no 802.1X guard is the reason.
    """
    with Outage(leaf(leaf_names[-1])):
        reply = ones.release(bound_tenant.tenant, [bound_tenant.host.name])

    dot1x_codes = {"DOT1X_NOT_APPLIED", "DOT1X_NOT_CONFIGURED", "OPERATION_IN_PROGRESS",
                   "SHARED_SERVER_NOT_SUPPORTED", "ALLOCATION_MODE_NOT_ALLOWED"}
    assert reply.code not in dot1x_codes, "an 802.1X check refused the release:\n{}".format(reply)


# --------------------------------------------------------------------------- entry points


def test_e2e_2e_the_allocation_entry_point(ones, dynamic_tenant, radius, server, leaf):
    """E2E-2E — `PATCH /fabrics/{f}/tenants/{t}` is the allocation entry point on an
    ONES-controlled fabric, and it attaches the whole server.

    ADD and DELETE both go through it. `assignGpusToTenant` and `releaseGpusFromTenant` DO have a
    REST surface — `POST /tenants/{t}/gpuAllocations`, see E2E-2I below — but it is refused on an
    ONES-controlled fabric like this one, so this PATCH remains the only way in here.
    `autoAllocateGpusToTenantsUnlocked` and `attachTenantDhcp` stay unit-test territory.
    """
    s1 = server("S1")
    ones.allocate(dynamic_tenant, [s1.name]).expect(200)
    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=dynamic_tenant,
                                             expected_count=len(s1.rails)), timeout=BIND_TIMEOUT)

    ones.release(dynamic_tenant, [s1.name]).expect(200)
    for rail in s1.rails:
        assert not leaf(rail["leaf"]).port_has_dot1x(rail["port"]), rail


def test_e2e_2f_north_south_attachments(optional):
    """E2E-2F — a dynamic tenant on a fabric that also has frontend/storage leaves."""
    if not optional.get("north_south_fabric"):
        pytest.skip("no fabric with north-south leaves in testbed.yaml")
    pytest.skip("set optional.north_south_fabric and run this case against that fabric")


# ------------------------------------------- the per-GPU entry point (GFX-6881, externally managed)
#
# `POST /fabrics/{f}/tenants/{t}/gpuAllocations` is the second allocation entry point, and
# GFX-6881 put it under the same 802.1X guard as the PATCH — `checkGpuAllocation` runs before
# anything is stored or pushed. It only applies to externally managed fabrics; the cases below
# that need one skip on an ONES-controlled bed, and E2E-2I asserts that refusal itself.


def external_fabric(ones, optional):
    """An `Ones` bound to the externally managed fabric of the bed, and its GPU allocations."""
    fabric = optional.get("ew_tenant_aware_external_fabric")
    gpus = optional.get("external_gpus")
    if not fabric or not gpus:
        pytest.skip("testbed.yaml has no optional.ew_tenant_aware_external_fabric with "
                    "optional.external_gpus")
    return Ones(ones.base_url, ones.token, fabric), gpus


def test_e2e_2i_per_gpu_entry_point_refused_on_an_ones_fabric(ones, dynamic_tenant, server,
                                                               testbed):
    """E2E-2I — the per-GPU entry point belongs to externally managed fabrics only.

    On an ONES-controlled fabric the whole server is attached by the PATCH, which writes the Gpus
    table itself; running the per-GPU path here would double-write ownership. It is refused
    before the 802.1X guard is ever reached, so this runs on the ordinary bed.
    """
    if testbed.get("externally_managed"):
        pytest.skip("this bed IS externally managed, so the per-GPU path is the supported one "
                    "here; the refusal only exists on an ONES-controlled fabric")
    s1 = server("S1")
    ones.allocate_gpus(dynamic_tenant, {s1.name: ["G0"]}) \
        .expect(409, "FABRIC_NOT_EXTERNALLY_MANAGED")


@pytest.fixture
def external_tenant(request, ones, testbed, optional, config_body, server):
    """An applied configuration, a dynamic tenant, and one server attached — on this bed.

    The per-GPU path only exists on an externally managed fabric, and this bed is one, so the
    ordinary `ones` client is the right client. The server is attached with the whole-server
    PATCH first (that is what `gpuAllocations` means by "already attached"); on this fabric that
    PATCH deliberately configures no east-west port, which is precisely what leaves the GPU
    ports for the per-GPU call to claim.
    """
    if not testbed.get("externally_managed"):
        pytest.skip("the per-GPU entry point needs an externally managed, E-W tenant-aware bed")
    gpus = optional.get("external_gpus") or {}
    request.getfixturevalue("clean_fabric")

    reply = ones.put_config(config_body()).expect(201)
    assert reply.config["status"]["state"] == "applied", reply
    ones.create_tenant(RED, max_gpus=8, allocation_mode="dynamic").expect(201)
    host = server("S1")
    # Shared is legitimate here: on this fabric the attach claims no east-west port.
    ones.allocate(RED, [host.name], shared=True).expect(200)
    return RED, host, gpus.get("su", 0)


def ports_with_dot1x(host, leaves):
    """The (leaf, port) rails of `host` that currently carry 802.1X."""
    return {(r["leaf"], r["port"]) for r in host.rails
            if leaves[r["leaf"]].port_has_dot1x(r["port"])}


def test_e2e_2j_per_gpu_allocation_configures_only_those_gpus(external_tenant, ones, leaves):
    """E2E-2J — the per-GPU entry point DOES configure east-west ports, and only the named GPUs.

    This is the heart of GFX-6881 on an externally managed fabric. The whole-server PATCH that
    `external_tenant` already ran left every rail untouched (E2E-20 proves that here); this call
    must put 802.1X on exactly the ports backing the two logical GPUs it names, and on no others.
    The G-number to port mapping is resolved by ServiceProvider, so the assertion is on the
    count and on the complement, not on which particular rails come back.
    """
    tenant, host, su = external_tenant
    assert ports_with_dot1x(host, leaves) == set(), \
        "the whole-server attach already configured east-west ports on an externally managed fabric"

    ones.allocate_gpus(tenant, {host.name: ["G0", "G1"]}, su=su).expect(200)

    configured = ports_with_dot1x(host, leaves)
    assert len(configured) == 2, \
        "expected 802.1X on exactly the 2 rails backing G0 and G1, got {}: {}".format(
            len(configured), sorted(configured))

    ones.release_gpus(tenant, {host.name: ["G0", "G1"]}, su=su).expect(200)
    assert ports_with_dot1x(host, leaves) == set(), \
        "802.1X stayed behind after the per-GPU release"


def test_e2e_2k_per_gpu_allocation_refused_during_a_job(external_tenant, ones):
    """E2E-2K — a configuration job holds the per-GPU entry point too, not just the PATCH."""
    tenant, host, su = external_tenant
    ones.patch_config({"reauthenticationInterval": 120}, if_match="*", acknowledge=True,
                      prefer="respond-async").expect(202)

    reply = ones.allocate_gpus(tenant, {host.name: ["G0"]}, su=su)
    assert reply.status in (200, 409), reply
    if reply.status == 409:
        assert reply.code == "OPERATION_IN_PROGRESS", \
            "a running job refused the per-GPU call for the wrong reason:\n{}".format(reply)


def test_e2e_2l_shared_servers_allowed_on_the_per_gpu_path(external_tenant, ones):
    """E2E-2L — the shared-server refusal is scoped to the whole-server attach.

    GFX-6881 is explicit: each GPU port gets one tenant, so on the per-GPU path the servers may
    be shared between tenants. The server `external_tenant` attached is shared, so this call
    must simply succeed — asserting merely "not SHARED_SERVER_NOT_SUPPORTED" would pass on any
    other error and prove nothing.
    """
    tenant, host, su = external_tenant
    ones.allocate_gpus(tenant, {host.name: ["G0"]}, su=su).expect(200)


def test_e2e_2g_several_servers_in_one_call(ones, dynamic_tenant, radius, server, leaf):
    """E2E-2G — one PATCH may carry several servers, and all of their rails bind."""
    s1, s2 = server("S1"), server("S2")
    ones.allocate(dynamic_tenant, [s1.name, s2.name]).expect(200)

    for host in (s1, s2):
        for rail in host.rails:
            assert leaf(rail["leaf"]).port_has_dot1x(rail["port"]), rail

    radius.apply()
    expected = len(s1.rails) + len(s2.rails)
    assert wait_until(lambda: ones.all_bound(tenant=dynamic_tenant, expected_count=expected),
                      timeout=BIND_TIMEOUT), ones.sessions(tenant=dynamic_tenant)
    assert len(ones.port_mappings()) == expected, ones.port_mappings()


def test_e2e_2h_delete_a_tenant_holding_servers(ones, bound_tenant):
    """E2E-2H — a tenant that still holds servers cannot be deleted."""
    reply = ones.delete_tenant(bound_tenant.tenant)
    assert reply.status == 409, reply
    assert "GPUS_ALLOCATED" in (reply.code or reply.text), reply
