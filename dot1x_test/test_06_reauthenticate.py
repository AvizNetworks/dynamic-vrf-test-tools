"""Testplan 3.6 — re-authenticate (E2E-80 … E2E-87).

The endpoint ends the authorized sessions on a tenant's ports; each host logs in again within
seconds and gets whatever VRF RADIUS returns *now*. It never keeps a host out.

A de-authenticate action is polled on the leaf, which answers `running` to the first poll and
`action_success` afterwards — `running` is a non-final state, not a failure.
"""

import pytest

from conftest import SESSION_END_TIMEOUT, BIND_TIMEOUT, BLUE, REAUTH_TIMEOUT, STATIC
from lib.leaf import Outage
from lib.wait import wait_until


def session_ids(ones, tenant):
    return {(s["hostname"], s["interface"]): s.get("sessionId")
            for s in ones.sessions(tenant=tenant)}


@pytest.mark.smoke
def test_e2e_80_whole_tenant(bound_tenant, ones):
    """E2E-80 — every session ends and every host comes back, with a new session id."""
    before = session_ids(ones, bound_tenant.tenant)

    reply = ones.reauthenticate(bound_tenant.tenant).expect(200)
    assert reply.data["deauthenticated"] == len(bound_tenant.rails), reply.data
    assert reply.data["failed"] == 0, reply.data
    assert len(reply.data["ports"]) == len(bound_tenant.rails), reply.data
    assert all(port["result"] == "deauthenticated" for port in reply.data["ports"]), reply.data

    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=REAUTH_TIMEOUT), ones.sessions(tenant=bound_tenant.tenant)
    after = session_ids(ones, bound_tenant.tenant)
    # Without this, an empty session list makes both assertions below pass while proving
    # nothing: {} == {} holds, and `all(...)` over no ports is vacuously true.
    assert len(before) == len(bound_tenant.rails), \
        "expected a session per rail before the re-authentication: {}".format(before)
    assert set(after) == set(before)
    assert all(after[port] != before[port] for port in before), \
        "a session id survived a re-authentication: {} -> {}".format(before, after)


def test_e2e_81_one_port(bound_tenant, ones):
    """E2E-81 — naming one port leaves every other session alone."""
    rail = bound_tenant.rails[0]
    before = session_ids(ones, bound_tenant.tenant)
    target = (rail["leaf"], rail["port"])

    reply = ones.reauthenticate(
        bound_tenant.tenant,
        ports=[{"hostname": rail["leaf"], "interface": rail["port"]}]).expect(200)
    assert reply.data["deauthenticated"] == 1, reply.data
    assert len(reply.data["ports"]) == 1, reply.data

    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=REAUTH_TIMEOUT), ones.sessions(tenant=bound_tenant.tenant)
    after = session_ids(ones, bound_tenant.tenant)
    assert after[target] != before[target], "the named port did not re-authenticate"
    for port in before:
        if port != target:
            assert after[port] == before[port], "{} was disturbed as well".format(port)


def test_e2e_82_port_of_another_tenant(bound_tenant, ones, server, tenant_gpus, radius):
    """E2E-82 — a port the tenant does not own is a validation error, not a silent no-op."""
    other = server("S2")
    ones.create_tenant(BLUE, max_gpus=tenant_gpus, allocation_mode="dynamic").expect(201)
    ones.allocate(BLUE, [other.name]).expect(200)

    rail = other.rails[0]
    reply = ones.reauthenticate(
        bound_tenant.tenant,
        ports=[{"hostname": rail["leaf"], "interface": rail["port"]}])
    reply.expect(400, "VALIDATION_FAILED")


def test_e2e_83_no_session(bound_tenant, ones):
    """E2E-83 — a port with nobody on it is reported `no_session`, and the call still succeeds."""
    rail = bound_tenant.rails[0]
    host = bound_tenant.host
    # Same precondition as E2E-75: with reauthTimeoutIgnore on (the default) the leaf keeps the
    # session after the supplicant goes, so there would never be a port with "no session" to ask
    # about.
    # acknowledge=True is required: turning this off makes every leaf re-authenticate its
    # hosts, and with a dynamic tenant present the product refuses the change outright
    # (409 DISRUPTION_NOT_ACKNOWLEDGED) unless the caller accepts that.
    ones.patch_config({"reauthTimeoutIgnore": False}, if_match="*",
                      acknowledge=True).expect(200)
    host.supplicant_stop(rail["dev"])
    try:
        def gone():
            rows = ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
            return any(row["interface"] == rail["port"]
                       and row["state"] == "awaiting_authentication" for row in rows)

        assert wait_until(gone, timeout=SESSION_END_TIMEOUT), \
            ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])

        reply = ones.reauthenticate(
            bound_tenant.tenant,
            ports=[{"hostname": rail["leaf"], "interface": rail["port"]}]).expect(200)
        assert reply.data["ports"][0]["result"] == "no_session", reply.data
    finally:
        host.supplicant_start(rail["dev"])


def test_e2e_84_static_tenant(ones, per_tenant_config, server, tenant_gpus):
    """E2E-84 — a static tenant has no 802.1X sessions to end."""
    ones.create_tenant(STATIC, max_gpus=tenant_gpus, allocation_mode="static").expect(201)
    ones.allocate(STATIC, [server("S1").name]).expect(200)
    ones.reauthenticate(STATIC).expect(409, "ALLOCATION_MODE_NOT_ALLOWED")


@pytest.mark.changes_radius
def test_e2e_85_picks_up_a_new_radius_rule(bound_tenant, ones, radius, server, tenant_gpus):
    """E2E-85 — the repair path for E2E-77: fix the rule, re-authenticate, and it binds again."""
    other = server("S2")
    ones.create_tenant(BLUE, max_gpus=tenant_gpus, allocation_mode="dynamic").expect(201)
    ones.allocate(BLUE, [other.name]).expect(200)
    radius.apply()

    rail = bound_tenant.rails[0]
    kept = radius.snapshot()
    try:
        radius.set_vrf(rail["leaf"], rail["port"], "Vrf" + BLUE)
        ones.reauthenticate(bound_tenant.tenant,
                            ports=[{"hostname": rail["leaf"], "interface": rail["port"]}])
        assert wait_until(
            lambda: any(row["interface"] == rail["port"] and row["state"] == "vrf_mismatch"
                        for row in ones.sessions(tenant=bound_tenant.tenant,
                                                 hostname=rail["leaf"])),
            timeout=BIND_TIMEOUT), "the mismatch was never reached, so the repair proves nothing"

        radius.restore(kept)
        ones.reauthenticate(bound_tenant.tenant,
                            ports=[{"hostname": rail["leaf"], "interface": rail["port"]}])
        assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                                 expected_count=len(bound_tenant.rails)),
                          timeout=BIND_TIMEOUT), ones.sessions(tenant=bound_tenant.tenant)
    finally:
        radius.restore(kept)


@pytest.mark.leaf_outage
def test_e2e_86_leaf_unreachable(bound_tenant, ones, leaves, leaf_names):
    """E2E-86 — the reachable leaves are still processed, and the answer lists every port."""
    victim = leaves[leaf_names[-1]]
    with Outage(victim):
        reply = ones.reauthenticate(bound_tenant.tenant)
        reply.expect(502, "SWITCH_UNREACHABLE")
        ports = (reply.data or {}).get("ports") or []
        assert len(ports) == len(bound_tenant.rails), reply.data

        for port in ports:
            if port["hostname"] == victim.hostname:
                assert port["result"] == "failed", port
            else:
                assert port["result"] in ("deauthenticated", "no_session"), port


def test_e2e_87_scoped_to_one_tenant(bound_tenant, ones, radius, server, tenant_gpus):
    """E2E-87 — re-authenticating one tenant does not touch another tenant's sessions."""
    other = server("S2")
    ones.create_tenant(BLUE, max_gpus=tenant_gpus, allocation_mode="dynamic").expect(201)
    ones.allocate(BLUE, [other.name]).expect(200)
    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=BLUE, expected_count=len(other.rails)),
                      timeout=BIND_TIMEOUT), ones.sessions(tenant=BLUE)

    untouched_before = session_ids(ones, bound_tenant.tenant)
    ones.reauthenticate(BLUE).expect(200)
    assert wait_until(lambda: ones.all_bound(tenant=BLUE, expected_count=len(other.rails)),
                      timeout=REAUTH_TIMEOUT), ones.sessions(tenant=BLUE)
    assert session_ids(ones, bound_tenant.tenant) == untouched_before, \
        "the other tenant's sessions were re-authenticated as well"
