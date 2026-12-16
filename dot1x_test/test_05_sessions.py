"""Testplan 3.5 — sessions (E2E-70 … E2E-79).

Every case starts from a bound tenant. Two of them edit RADIUS rules to produce states that
cannot otherwise be reached on purpose: `vrf_mismatch` and a rejected login.

Where the switch's own view is checked, it is read as JSON. The text table prints fixed-width
columns with blank cells and a two-token `NOT AUTHORIZED`, so positions cannot be trusted.
"""

import pytest

from conftest import SESSION_END_TIMEOUT, BLUE, REAUTH_TIMEOUT, BIND_TIMEOUT
from lib.leaf import Outage
from lib.wait import wait_until


@pytest.mark.smoke
def test_e2e_70_bound_row(bound_tenant, ones, leaf):
    """E2E-70 — one row per rail, complete, and agreeing with the leaf itself."""
    sessions = ones.sessions(tenant=bound_tenant.tenant)
    assert len(sessions) == len(bound_tenant.rails), sessions

    by_port = {(s["hostname"], s["interface"]): s for s in sessions}
    for rail in bound_tenant.rails:
        session = by_port.get((rail["leaf"], rail["port"]))
        assert session, "no session row for {} {}".format(rail["leaf"], rail["port"])
        assert session["state"] == "bound", session
        assert session["expectedVrf"] == session["actualVrf"] == bound_tenant.vrf, session
        assert session["serverName"] == bound_tenant.host.name, session
        for field in ("username", "macAddress", "sessionId"):
            assert session.get(field), "{} is missing from {}".format(field, session)
        assert leaf(rail["leaf"]).port_authorized(rail["port"]), \
            "{} {} is not authorized on the switch itself".format(rail["leaf"], rail["port"])


def test_e2e_71_filters(bound_tenant, ones):
    """E2E-71 — each filter narrows the list, and `total` follows it."""
    everything = ones.sessions_reply()
    all_rows = everything.data["sessions"]
    assert everything.data["total"] == len(all_rows), everything.data

    one_leaf = bound_tenant.rails[0]["leaf"]
    for name, value, key in (("state", "bound", "state"),
                             ("hostname", one_leaf, "hostname"),
                             ("serverName", bound_tenant.host.name, "serverName"),
                             ("tenantName", bound_tenant.tenant, "tenantName")):
        reply = ones.sessions_reply(**{name: value})
        rows = reply.data["sessions"]
        assert rows, "filter {}={} returned nothing".format(name, value)
        assert all(row.get(key) == value for row in rows), rows
        assert reply.data["total"] == len(rows), reply.data

    assert len(ones.sessions(hostname=one_leaf)) < len(all_rows) or len(all_rows) == 1


def test_e2e_72_paging(bound_tenant, ones):
    """E2E-72 — every row once, and no cursor on the last page."""
    expected = len(ones.sessions(tenant=bound_tenant.tenant))
    seen, cursor, pages = [], None, 0
    while True:
        reply = ones.sessions_reply(tenant=bound_tenant.tenant, limit=1, cursor=cursor)
        reply.expect(200)
        rows = reply.data["sessions"]
        assert len(rows) <= 1, reply.data
        seen += [(row["hostname"], row["interface"]) for row in rows]
        cursor = reply.data.get("nextCursor")
        pages += 1
        assert pages <= expected + 1, "paging did not end"
        if not cursor:
            break
    assert len(seen) == expected, seen
    assert len(set(seen)) == len(seen), "a row came back twice: {}".format(seen)


def test_e2e_73_invalid_query(bound_tenant, ones):
    """E2E-73 — every bad parameter is reported, in one answer."""
    reply = ones.sessions_reply(limit=0, state="foo", cursor="xyz")
    reply.expect(400, "VALIDATION_FAILED")
    for field in ("limit", "state", "cursor"):
        assert field in reply.fields, "{} missing from {}".format(field, reply.fields)

    ones.sessions_reply(limit=501).expect(400, "VALIDATION_FAILED")
    ones.sessions_reply(includeUnallocated="yes").expect(400, "VALIDATION_FAILED")


def test_e2e_74_tenant_endpoint(bound_tenant, ones):
    """E2E-74 — the tenant's own rows, and a 404 for a tenant that does not exist."""
    rows = ones.sessions(tenant=bound_tenant.tenant)
    assert rows and all(row["tenantName"] == bound_tenant.tenant for row in rows), rows
    assert ones.sessions_reply(tenant="t1xnope").status == 404


def test_e2e_75_no_supplicant(bound_tenant, ones):
    """E2E-75 — with the supplicant stopped the port is allocated but nobody is on it."""
    rail = bound_tenant.rails[0]
    host = bound_tenant.host
    # The session only ends if the leaf is allowed to act on a re-authentication timeout.
    # `reauthTimeoutIgnore` defaults to true (Dot1xConfigService.DEFAULT_REAUTH_TIMEOUT_IGNORE),
    # and with it the leaf keeps the session as AUTHORIZED_REAUTH_TIMEOUT — which the product
    # counts as authorised (LeafSession.AUTHORIZED_STATUSES) — so the port would never report
    # `awaiting_authentication` no matter how long the test waits. Turning it off is the
    # precondition for this case, not an extra assertion.
    # acknowledge=True is required: turning this off makes every leaf re-authenticate its
    # hosts, and with a dynamic tenant present the product refuses the change outright
    # (409 DISRUPTION_NOT_ACKNOWLEDGED) unless the caller accepts that.
    ones.patch_config({"reauthTimeoutIgnore": False}, if_match="*",
                      acknowledge=True).expect(200)
    host.supplicant_stop(rail["dev"])
    try:
        def awaiting():
            rows = ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
            return any(row["interface"] == rail["port"]
                       and row["state"] == "awaiting_authentication" for row in rows)

        # The leaf drops the session on its own; nothing is pushed to make this happen.
        assert wait_until(awaiting, timeout=SESSION_END_TIMEOUT), \
            ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
    finally:
        host.supplicant_start(rail["dev"])


@pytest.mark.changes_radius
def test_e2e_76_wrong_password(bound_tenant, ones, radius):
    """E2E-76 — a login RADIUS refuses leaves the port shut.

    The rule's expected password is changed rather than the host's, which is the same mismatch
    from the other end and does not need the supplicant reconfigured.
    """
    rail = bound_tenant.rails[0]
    kept = radius.snapshot()
    try:
        radius.set_password(rail["leaf"], rail["port"], "not-the-password")
        ones.reauthenticate(bound_tenant.tenant,
                            ports=[{"hostname": rail["leaf"], "interface": rail["port"]}])

        def rejected():
            rows = ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
            return any(row["interface"] == rail["port"] and row["state"] == "rejected"
                       for row in rows)

        assert wait_until(rejected, timeout=BIND_TIMEOUT), \
            ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
        assert bound_tenant.host.cannot_ping(rail["gateway"], rail["dev"])
    finally:
        radius.restore(kept)


@pytest.mark.changes_radius
def test_e2e_77_wrong_vrf(bound_tenant, ones, radius, server, tenant_gpus, leaf):
    """E2E-77 — a VRF that exists on the leaf but is not the tenant's is an anomaly, not an error.

    ONES reports `vrf_mismatch` and changes nothing on the switch: the leaf is doing what RADIUS
    told it, and guessing would be worse.
    """
    other = server("S2")
    ones.create_tenant(BLUE, max_gpus=tenant_gpus, allocation_mode="dynamic").expect(201)
    ones.allocate(BLUE, [other.name]).expect(200)
    radius.apply()

    rail = bound_tenant.rails[0]
    kept = radius.snapshot()
    before = leaf(rail["leaf"]).config_commands()
    try:
        radius.set_vrf(rail["leaf"], rail["port"], "Vrf" + BLUE)
        ones.reauthenticate(bound_tenant.tenant,
                            ports=[{"hostname": rail["leaf"], "interface": rail["port"]}])

        def mismatched():
            rows = ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
            return any(row["interface"] == rail["port"] and row["state"] == "vrf_mismatch"
                       for row in rows)

        assert wait_until(mismatched, timeout=BIND_TIMEOUT), \
            ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
        assert leaf(rail["leaf"]).config_commands() == before, \
            "ONES changed the leaf because of a VRF mismatch"
    finally:
        radius.restore(kept)


@pytest.mark.changes_radius
def test_e2e_78_vrf_not_on_the_leaf(bound_tenant, ones, radius):
    """E2E-78 — a VRF the leaf does not have cannot be joined, so the login fails."""
    rail = bound_tenant.rails[0]
    kept = radius.snapshot()
    try:
        radius.set_vrf(rail["leaf"], rail["port"], "VrfDoesNotExist")
        ones.reauthenticate(bound_tenant.tenant,
                            ports=[{"hostname": rail["leaf"], "interface": rail["port"]}])

        def rejected():
            rows = ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
            return any(row["interface"] == rail["port"]
                       and row["state"] in ("rejected", "awaiting_authentication")
                       for row in rows)

        assert wait_until(rejected, timeout=BIND_TIMEOUT), \
            ones.sessions(tenant=bound_tenant.tenant, hostname=rail["leaf"])
    finally:
        radius.restore(kept)


@pytest.mark.leaf_outage
def test_e2e_79_leaf_unreachable(bound_tenant, ones, leaves, leaf_names):
    """E2E-79 — one silent leaf does not spoil the answer: its rows say `unknown` and it is named."""
    victim = leaves[leaf_names[-1]]
    with Outage(victim):
        reply = ones.sessions_reply(tenant=bound_tenant.tenant).expect(200)
        assert victim.hostname in (reply.data.get("unreachableLeaves") or []), reply.data

        rows = reply.data["sessions"]
        for row in rows:
            if row["hostname"] == victim.hostname:
                assert row["state"] == "unknown", row
            else:
                assert row["state"] == "bound", row
