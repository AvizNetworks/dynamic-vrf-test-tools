"""Testplan 3.9 — resilience (E2E-110 … E2E-127).

What a RADIUS outage, a disruptive change, an unreachable leaf and a reboot do to a fabric with
bound hosts. The leaf-outage cases block the NVUE port rather than the whole leaf, so the test
can still read the switch and always undo the rule.
"""

import time

import pytest

from conftest import (ALLOCATE_TIMEOUT, APPLY_TIMEOUT, BIND_TIMEOUT, BLUE, RED,
                      REAUTH_TIMEOUT)
from lib.leaf import Outage
from lib.wait import wait_until


@pytest.mark.changes_radius
@pytest.mark.slow
def test_e2e_110_radius_outage(bound_tenant, ones, radius):
    """E2E-110 — RADIUS goes away, the sessions stay up, and ONES says why."""
    interval = ones.get_config().data["reauthenticationInterval"]
    radius.stop()
    try:
        def unreachable():
            return all(row["state"] == "bound_radius_unreachable"
                       for row in ones.sessions(tenant=bound_tenant.tenant))

        assert wait_until(unreachable, timeout=interval * 3 + 60, interval=10), \
            ones.sessions(tenant=bound_tenant.tenant)
        assert bound_tenant.host.reaches_all_gateways(), \
            "traffic stopped although the sessions were kept"
    finally:
        radius.start()


@pytest.mark.changes_radius
@pytest.mark.slow
def test_e2e_111_reauthenticate_during_outage(bound_tenant, ones, radius):
    """E2E-111 — ONES will not end a session it knows cannot be re-established."""
    radius.stop()
    try:
        assert wait_until(
            lambda: any(row["state"] == "bound_radius_unreachable"
                        for row in ones.sessions(tenant=bound_tenant.tenant)),
            timeout=240, interval=10), ones.sessions(tenant=bound_tenant.tenant)

        reply = ones.reauthenticate(bound_tenant.tenant).expect(200)
        assert reply.data["skipped"] == len(bound_tenant.rails), reply.data
        assert all(port["result"] == "skipped_radius_unreachable"
                   for port in reply.data["ports"]), reply.data
        assert bound_tenant.host.reaches_all_gateways(), "the hosts were dropped anyway"
    finally:
        radius.start()


@pytest.mark.changes_radius
@pytest.mark.slow
def test_e2e_112_force_during_outage(bound_tenant, ones, radius):
    """E2E-112 — `force` ends them regardless, and they come back on their own afterwards."""
    radius.stop()
    try:
        assert wait_until(
            lambda: any(row["state"] == "bound_radius_unreachable"
                        for row in ones.sessions(tenant=bound_tenant.tenant)),
            timeout=240, interval=10), ones.sessions(tenant=bound_tenant.tenant)

        reply = ones.reauthenticate(bound_tenant.tenant, force=True).expect(200)
        assert reply.data["deauthenticated"] == len(bound_tenant.rails), reply.data
        assert wait_until(
            lambda: all(row["state"] in ("rejected", "awaiting_authentication")
                        for row in ones.sessions(tenant=bound_tenant.tenant)),
            timeout=BIND_TIMEOUT), ones.sessions(tenant=bound_tenant.tenant)
    finally:
        radius.start()

    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=BIND_TIMEOUT * 2), \
        "the hosts did not come back once RADIUS returned"


def test_e2e_113_disruption_needs_acknowledgement(bound_tenant, ones):
    """E2E-113 — a change that drops live sessions is not made by accident."""
    ones.patch_config({"reauthTimeoutIgnore": False},
                      if_match="*").expect(409, "DISRUPTION_NOT_ACKNOWLEDGED")
    assert ones.get_config().data["reauthTimeoutIgnore"] is True


@pytest.mark.disruptive
def test_e2e_114_disruptive_change_one_leaf_at_a_time(bound_tenant, ones):
    """E2E-114 — acknowledged, the change goes through, and the hosts come back.

    A disruptive job takes the leaves one at a time; what the suite can see of that is that no
    rail lost *everything* while it ran, and that every host is bound afterwards. A rail that
    never recovered, or a job that was not marked disruptive, fails here.
    """
    pings = [(rail, bound_tenant.host.ping_background(rail["gateway"], rail["dev"],
                                                      seconds=APPLY_TIMEOUT))
             for rail in bound_tenant.rails[:2]]

    reply = ones.patch_config({"reauthTimeoutIgnore": False},
                              if_match="*", acknowledge=True).expect(200)
    assert reply.job["disruptive"] is True, reply.job

    for rail, running in pings:
        loss = running.loss()
        assert loss < 100.0, "{} lost every packet across the change".format(rail["dev"])

    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=BIND_TIMEOUT * 2), ones.sessions(tenant=bound_tenant.tenant)


@pytest.mark.disruptive
@pytest.mark.changes_radius
def test_e2e_115_secret_rotation(bound_tenant, ones, radius):
    """E2E-115 — the secret changes on both sides and the hosts end up bound again."""
    new_secret = "rotated-" + str(int(time.time()))
    secret_file = "/tmp/dot1x-rotated-secret"
    radius.write(secret_file, new_secret + "\n")
    try:
        ones.patch_config({"radiusServer": {"sharedSecret": new_secret}},
                          if_match="*", acknowledge=True).expect(200)
        radius.sync(restart=False, extra=("--secret-file", secret_file)).expect_ok()
        radius.make_readable()
        radius.restart()

        assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                                 expected_count=len(bound_tenant.rails)),
                          timeout=BIND_TIMEOUT * 2), ones.sessions(tenant=bound_tenant.tenant)
    finally:
        radius.runner.run("rm -f " + secret_file)


@pytest.mark.leaf_outage
def test_e2e_116_leaf_unreachable_stop(per_tenant_config, ones, leaves, leaf_names):
    """E2E-116 — with `stop`, one unreachable leaf means no leaf is touched."""
    victim = leaves[leaf_names[-1]]
    victim.nv_set("system dot1x reauthentication-interval 120").expect_ok()
    with Outage(victim):
        reply = ones.sync_config()
        reply.expect(502, "SWITCH_UNREACHABLE")
        states = reply.leaf_states()
        assert states.get(victim.hostname) == "failed", reply
        assert set(v for k, v in states.items() if k != victim.hostname) == {"skipped"}, reply


@pytest.mark.leaf_outage
def test_e2e_117_leaf_unreachable_continue(per_tenant_config, ones, leaves, leaf_names):
    """E2E-117 — with `continue` the rest is configured, and a later sync finishes the job."""
    victim = leaves[leaf_names[-1]]
    for leaf in leaves.values():
        leaf.nv_set("system dot1x reauthentication-interval 120")

    with Outage(victim):
        reply = ones.sync_config(body={"onFailure": "continue"})
        reply.expect(502, "SWITCH_UNREACHABLE")
        states = reply.leaf_states()
        assert "applied" in set(v for k, v in states.items() if k != victim.hostname), reply
        assert ones.get_config().data["status"]["state"] == "partially_applied"

    reply = ones.sync_config().expect(200)
    assert ones.get_config().data["status"]["state"] == "applied", reply
    assert set(ones.drift_states().values()) == {"in_sync"}


@pytest.mark.slow
def test_e2e_118_leaf_reboot(bound_tenant, ones, leaves, leaf_names):
    """E2E-118 — the configuration is persistent, and the hosts log in again by themselves."""
    victim = leaves[leaf_names[0]]
    before = victim.dot1x_lines()
    victim.ssh.run_sudo("reboot", timeout=30)

    assert wait_until(lambda: not victim.ssh.reachable(timeout=5), timeout=120, interval=5), \
        "the leaf never went down"
    assert wait_until(lambda: victim.ssh.reachable(timeout=10), timeout=900, interval=15), \
        "the leaf did not come back"
    assert wait_until(lambda: victim.api_status() == 401, timeout=600, interval=15), \
        "the NVUE API did not come back"

    assert victim.dot1x_lines() == before, "the 802.1X configuration did not survive the reboot"
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=BIND_TIMEOUT * 3), ones.sessions(tenant=bound_tenant.tenant)


@pytest.mark.slow
def test_e2e_119_leaf_restore(bound_tenant, ones, optional, leaves):
    """E2E-119 — after a restore, ONES puts the 802.1X configuration back on the leaf.

    `POST /restoreconfig` wants `[{"ip": ..., "timestamp": "ddMMyyyyHHmmss"}]`, and the timestamp
    must name a backup that exists. The suite will not guess one: give it in testbed.yaml as
    `optional.restore: {leaf: <hostname>, timestamp: <ddMMyyyyHHmmss>}`.
    """
    restore = optional.get("restore")
    if not restore:
        pytest.skip("testbed.yaml has no optional.restore (leaf and backup timestamp)")

    victim = leaves[restore["leaf"]]
    reply = ones.post("//restoreconfig",
                      body=[{"ip": victim.mgmt, "timestamp": restore["timestamp"]}])
    assert reply.status < 400, reply

    assert wait_until(lambda: victim.dot1x_lines(), timeout=900, interval=15), \
        "802.1X did not come back on the restored leaf"
    assert set(ones.drift_states().values()) == {"in_sync"}, ones.drift_states()
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=BIND_TIMEOUT * 3), ones.sessions(tenant=bound_tenant.tenant)


@pytest.mark.manual
def test_e2e_120_rma():
    """E2E-120 — replacing a leaf needs a person and a second switch."""
    pytest.skip("run the RMA flow by hand and then check as in E2E-119; testplan 3.9")


def test_e2e_121_delete_refused_with_a_dynamic_tenant(dynamic_tenant, ones):
    """E2E-121 — the configuration cannot go while a tenant depends on it."""
    ones.delete_config(if_match="*").expect(409, "DYNAMIC_TENANTS_EXIST")
    assert ones.get_config().status == 200


def test_e2e_122_edit_fabric_refused(per_tenant_config, ones, testbed):
    """E2E-122 — who owns the fabric, and whether its east-west ports carry tenants, cannot change
    underneath a configured fabric.

    GFX-6881 added `ewTenantAware` to the fields the gate guards: turning it off would strip the
    tenant VRF the 802.1X ports bind into, leaving the stored configuration unsupportable. Both
    edits must be refused with the same code.
    """
    # The gate only fires on a field that actually changes (Dot1xFabricGate.differs), so the
    # edit has to differ from what this bed already is. An externally managed fabric is already
    # isOnesControlled=false — asking for false again is a no-op and is correctly allowed —
    # but it is ewTenantAware=true, and turning that off would strip the tenant VRF the 802.1X
    # ports bind into. GFX-6881 added exactly that field to the guard.
    edit = ({"ewTenantAware": False} if testbed.get("externally_managed")
            else {"isOnesControlled": False})
    reply = ones.patch("/editFabricData", edit)
    assert reply.status == 409 and reply.code == "DOT1X_CONFIGURED", \
        "{} was not refused:\n{}".format(edit, reply)


@pytest.mark.manual
def test_e2e_123_fabric_delete():
    """E2E-123 — deleting and recreating a fabric is not something to automate against a lab."""
    pytest.skip("delete a disposable fabric that has a configuration, recreate it, check nothing "
                "is left; testplan 3.9")


@pytest.mark.hardware
def test_e2e_124_packets_during_rejected_logins(dynamic_tenant, ones, server, leaf):
    """E2E-124 — a rejected host must get nothing through, measured over 100 packets.

    The server is allocated to a dynamic tenant, so its rails run 802.1X, but RADIUS holds no
    rule for them: every login is rejected.
    """
    host = server("S1")
    ones.allocate(dynamic_tenant, [host.name]).expect(200)
    rail = host.rails[0]
    assert host.ping_loss(rail["gateway"], rail["dev"], count=100, deadline=120) == 100.0


def test_e2e_125_tenant_isolation(bound_tenant, ones, radius, server, tenant_gpus):
    """E2E-125 — two tenants on the same leaves reach their own gateways and not each other."""
    other = server("S2")
    ones.create_tenant(BLUE, max_gpus=tenant_gpus, allocation_mode="dynamic").expect(201)
    ones.allocate(BLUE, [other.name]).expect(200)
    radius.apply()
    assert wait_until(lambda: ones.all_bound(tenant=BLUE, expected_count=len(other.rails)),
                      timeout=BIND_TIMEOUT), ones.sessions(tenant=BLUE)

    assert bound_tenant.host.reaches_all_gateways()
    assert other.reaches_all_gateways()

    rail = other.rails[0]
    assert bound_tenant.host.cannot_ping(rail["gateway"], bound_tenant.rails[0]["dev"]), \
        "one tenant reached the other tenant's gateway"


@pytest.mark.hardware
@pytest.mark.slow
def test_e2e_126_many_ports(bound_tenant, ones, servers, radius):
    """E2E-126 — re-authenticate a tenant holding every server of the bed, and time it."""
    for host in servers.values():
        if host.name != bound_tenant.host.name:
            ones.allocate(bound_tenant.tenant, [host.name]).expect(200)
    radius.apply()
    total = sum(len(host.rails) for host in servers.values())
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant, expected_count=total),
                      timeout=BIND_TIMEOUT * 2), ones.sessions(tenant=bound_tenant.tenant)

    started = time.monotonic()
    ones.reauthenticate(bound_tenant.tenant).expect(200)
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant, expected_count=total),
                      timeout=BIND_TIMEOUT * 3), ones.sessions(tenant=bound_tenant.tenant)
    print("E2E-126: {} ports re-authenticated in {:.0f}s".format(total,
                                                                 time.monotonic() - started))


@pytest.mark.leaf_outage
def test_e2e_127_leaf_unreachable_during_tenant_work(bound_tenant, ones, leaves,
                                                     leaf_names, server):
    """E2E-127 — sync, allocate and release while one leaf is unreachable change no other leaf."""
    victim = leaves[leaf_names[-1]]
    other = server("S2")

    before = {name: leaf.config_commands() for name, leaf in leaves.items()
              if name != victim.hostname}
    with Outage(victim):
        sync_reply = ones.sync_config()
        assert sync_reply.status == 502 and sync_reply.code == "SWITCH_UNREACHABLE", sync_reply

        allocation = ones.allocate(bound_tenant.tenant, [other.name])
        assert allocation.status >= 400, allocation

        release = ones.release(bound_tenant.tenant, [bound_tenant.host.name])
        assert release.code not in ("DOT1X_NOT_APPLIED", "OPERATION_IN_PROGRESS"), release

    after = {name: leaf.config_commands() for name, leaf in leaves.items()
             if name != victim.hostname}
    for name in before:
        assert before[name] == after[name], \
            "{} was changed by an operation that could not reach every leaf".format(name)
