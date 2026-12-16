"""Testplan 3.2 — configuration life cycle (E2E-30 … E2E-52).

These write to the leaves. Each test starts from an empty fabric and leaves one behind.
"""

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import APPLY_TIMEOUT, RED, wait_until_idle
from lib.wait import poll_until, wait_until

FOREIGN_SERVER = "10.99.99.9"


def plant_foreign_radius(leaf):
    """Puts a RADIUS server on the leaf that ONES did not write.

    A RADIUS entry needs a `nas-identifier` or a `nas-ip-address` or NVUE refuses the whole
    revision, so both lines go in together.
    """
    leaf.nv_set("system dot1x radius nas-identifier {}".format(leaf.hostname),
                apply_now=False).expect_ok()
    leaf.nv_set("system dot1x radius server {} shared-secret notours".format(
        FOREIGN_SERVER)).expect_ok()


def remove_foreign_radius(leaf):
    leaf.nv_unset("system dot1x", apply_now=True)


# --------------------------------------------------------------------------- create and read


@pytest.mark.smoke
def test_e2e_30_create(ones, clean_fabric, config_body, leaves, testbed):
    """E2E-30 — a create reaches every leaf and writes exactly what ONES owns."""
    reply = ones.put_config(config_body()).expect(201)
    assert reply.version == 1, "a create is version 1: {}".format(reply.etag)

    status = reply.config["status"]
    assert status["state"] == "applied", reply
    assert status["leavesApplied"] == status["leavesTotal"] == len(testbed["leaves"]), reply
    assert set(reply.leaf_states().values()) == {"applied"}, reply

    for hostname, leaf in leaves.items():
        system = leaf.system_dot1x()
        assert system.get("dynamic-vrf") == "required", "{}: {}".format(hostname, system)
        assert system.get("reauthentication-interval") in (60, "60"), system

        servers = leaf.radius_servers()
        assert list(servers) == [testbed["radius"]["address"]], "{}: {}".format(hostname, servers)
        entry = servers[testbed["radius"]["address"]]
        assert str(entry.get("priority")) == "1", entry

        radius = system.get("radius", {})
        assert radius.get("nas-identifier") == hostname, radius
        assert radius.get("nas-ip-address") == leaf.mgmt, radius

        for host in [h for h in testbed["servers"].values()]:
            for rail in [r for r in host["rails"] if r["leaf"] == hostname]:
                assert not leaf.port_has_dot1x(rail["port"]), \
                    "per-tenant scope must not touch {} {} before an allocation".format(
                        hostname, rail["port"])


def test_e2e_31_secret_is_never_returned(ones, per_tenant_config, shared_secret, leaves):
    """E2E-31 — the API returns `sharedSecretSet`, and the leaf prints the secret as `*`."""
    reply = ones.get_config().expect(200)
    assert reply.data["radiusServer"]["sharedSecretSet"] is True, reply
    assert shared_secret not in json.dumps(reply.body), "the secret came back from the API"

    for hostname, leaf in leaves.items():
        text = "\n".join(leaf.dot1x_lines())
        assert shared_secret not in text, "the secret is readable on {}".format(hostname)


def test_e2e_32_repeat_is_a_no_op(ones, per_tenant_config, config_body, leaves):
    """E2E-32 — the same body again changes nothing on any leaf."""
    before = {name: leaf.dot1x_lines() for name, leaf in leaves.items()}
    reply = ones.put_config(config_body(), if_match=ones.current_version()).expect(200)
    assert set(reply.leaf_states().values()) == {"no_change"}, reply
    after = {name: leaf.dot1x_lines() for name, leaf in leaves.items()}
    assert before == after, "a no-op rewrote a leaf"


# --------------------------------------------------------------------------- preconditions


def test_e2e_33_if_match_is_required(ones, per_tenant_config, config_body):
    """E2E-33 — every write over an existing configuration needs the ETag."""
    ones.put_config(config_body()).expect(428, "PRECONDITION_REQUIRED")
    ones.patch_config({"preAuthLldp": "none"}).expect(428, "PRECONDITION_REQUIRED")
    ones.delete_config().expect(428, "PRECONDITION_REQUIRED")


def test_e2e_34_stale_if_match(ones, per_tenant_config):
    """E2E-34 — an old version is refused."""
    ones.patch_config({"preAuthLldp": "none"}, if_match=ones.current_version() - 1) \
        .expect(412, "PRECONDITION_FAILED")


def test_e2e_35_if_match_star(ones, per_tenant_config):
    """E2E-35 — `*` means "whatever version it is now"."""
    ones.patch_config({"preAuthLldp": "none"}, if_match="*").expect(200)


# --------------------------------------------------------------------------- patch


def test_e2e_36_patch_one_field(ones, per_tenant_config, leaves):
    """E2E-36 — one field changes, the others do not, and no host is disturbed."""
    before = ones.get_config().data
    reply = ones.patch_config({"preAuthLldp": "none"}, if_match=before["version"]).expect(200)
    assert reply.job["disruptive"] is False, reply

    after = ones.get_config().data
    assert after["preAuthLldp"] == "none", after
    assert after["version"] == before["version"] + 1, after
    for field in ("reauthenticationInterval", "reauthTimeoutIgnore", "radiusServer"):
        assert after[field] == before[field], field
    # The retired fields are in neither answer.
    for field in ("scope", "defaultAllocationMode"):
        assert field not in before and field not in after, field

    for leaf in leaves.values():
        assert any("pre-auth" in line and "none" in line for line in leaf.dot1x_lines()), \
            leaf.dot1x_lines()


def test_e2e_37_patch_radius_address_without_secret(ones, per_tenant_config, testbed):
    """E2E-37 — a new server needs its own secret; the stored one belongs to the old one."""
    reply = ones.patch_config({"radiusServer": {"address": testbed["spare_address"]}},
                              if_match="*")
    reply.expect(400, "VALIDATION_FAILED")
    assert any("sharedSecret" in field for field in reply.fields), reply


def test_e2e_38_patch_radius_address_with_secret(ones, per_tenant_config, testbed, leaves,
                                                 shared_secret):
    """E2E-38 — after the change each leaf has the new server and only that one."""
    spare = testbed["spare_address"]
    ones.patch_config({"radiusServer": {"address": spare, "sharedSecret": shared_secret}},
                      if_match="*", acknowledge=True).expect(200)
    for hostname, leaf in leaves.items():
        assert list(leaf.radius_servers()) == [spare], \
            "{} still has {}".format(hostname, list(leaf.radius_servers()))


def test_e2e_39_patch_radius_port_keeps_the_stored_secret(ones, bound_tenant, leaves):
    """E2E-39 — a port change without a secret keeps the stored one: the hosts bind again."""
    ones.patch_config({"radiusServer": {"authPort": 1822}}, if_match="*",
                      acknowledge=True).expect(200)
    for leaf in leaves.values():
        entry = list(leaf.radius_servers().values())[0]
        assert str(entry.get("authentication-port")) == "1822", entry

    ones.patch_config({"radiusServer": {"authPort": 1812}}, if_match="*",
                      acknowledge=True).expect(200)
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=180), \
        "the hosts did not bind again, so the stored secret was not kept: {}".format(
            ones.sessions(tenant=bound_tenant.tenant))


# --------------------------------------------------------------------------- drift and sync


def test_e2e_40_drift_is_clean_after_a_create(ones, per_tenant_config, leaf_names):
    """E2E-40 — nothing drifts right after an apply."""
    assert ones.drift_states() == {name: "in_sync" for name in leaf_names}


def test_e2e_41_drift_is_detected(ones, per_tenant_config, leaf, leaf_names):
    """E2E-41 — a change made behind ONES' back shows up on that leaf alone."""
    target = leaf_names[0]
    leaf(target).nv_set("system dot1x reauthentication-interval 120").expect_ok()
    try:
        states = ones.drift_states()
        assert states[target] == "drifted", states
        assert all(state == "in_sync" for name, state in states.items() if name != target), states
    finally:
        leaf(target).nv_set("system dot1x reauthentication-interval 60")


def test_e2e_42_sync_repairs_drift(ones, per_tenant_config, leaf, leaf_names):
    """E2E-42 — sync puts the drifted leaf back and leaves the others alone."""
    target = leaf_names[0]
    leaf(target).nv_set("system dot1x reauthentication-interval 120").expect_ok()

    reply = ones.sync_config().expect(200)
    states = reply.leaf_states()
    assert states[target] == "applied", reply
    assert all(state == "no_change" for name, state in states.items() if name != target), reply
    assert ones.drift_states() == {name: "in_sync" for name in leaf_names}


# --------------------------------------------------------------------------- jobs


def test_e2e_43_asynchronous_write(ones, per_tenant_config, leaves):
    """E2E-43 — `Prefer: respond-async` answers 202 and the job finishes in the background."""
    reply = ones.patch_config({"preAuthLldp": "ingress"}, if_match="*",
                              prefer="respond-async").expect(202)
    assert reply.headers.get("Preference-Applied") == "respond-async", dict(reply.headers)
    assert reply.headers.get("Operation-Location"), dict(reply.headers)
    operation_id = reply.data["operationId"]

    final = poll_until(lambda: ones.operation(operation_id),
                       lambda r: str((r.data or {}).get("status", "")).upper()
                       in ("SUCCESS", "FAILED", "ERROR"),
                       timeout=180, description="operation " + str(operation_id))
    assert str(final.data["status"]).upper() == "SUCCESS", final

    for leaf in leaves.values():
        assert any("ingress" in line for line in leaf.dot1x_lines()), leaf.dot1x_lines()


def test_e2e_44_idempotency_key(ones, clean_fabric, config_body):
    """E2E-44 — a repeated create with the same key returns the first job, and runs once."""
    key = "dot1x-e2e-" + uuid.uuid4().hex[:12]
    first = ones.put_config(config_body(), idempotency_key=key).expect(201)
    second = ones.put_config(config_body(), idempotency_key=key, if_match="*")
    assert second.status in (200, 201), second
    assert second.job["id"] == first.job["id"], \
        "a second job ran: {} vs {}".format(second.job["id"], first.job["id"])
    assert ones.current_version() == 1, "the second request bumped the version"


def test_e2e_51_concurrent_writes(ones, per_tenant_config):
    """E2E-51 — a second write while a job runs is refused, not queued behind it."""
    ones.patch_config({"reauthenticationInterval": 120}, if_match="*", acknowledge=True,
                      prefer="respond-async").expect(202)
    second = ones.patch_config({"preAuthLldp": "none"}, if_match="*")
    assert second.status == 409, second
    assert second.code == "OPERATION_IN_PROGRESS", second

    # Hand the fabric back settled. The job this test started is still running, and a
    # configuration cannot be deleted underneath one.
    assert wait_until_idle(ones), "the asynchronous job never finished"


# --------------------------------------------------------------------------- leaf refusals


def test_e2e_45_foreign_settings_stop(ones, clean_fabric, config_body, leaf, leaf_names, leaves):
    """E2E-45 — 802.1X settings ONES did not write stop the create, and nothing is applied."""
    target = leaf(leaf_names[-1])
    plant_foreign_radius(target)
    try:
        ones.put_config(config_body()).expect(409, "FOREIGN_DOT1X_CONFIG")
        for hostname, item in leaves.items():
            if hostname == target.hostname:
                continue
            assert item.dot1x_lines() == [], "{} was changed anyway".format(hostname)
        ones.get_config().expect(404, "DOT1X_NOT_CONFIGURED")
    finally:
        remove_foreign_radius(target)


def test_e2e_46_foreign_settings_continue(ones, clean_fabric, config_body, leaf, leaf_names,
                                          leaves):
    """E2E-46 — with `onFailure: continue` the other leaves are configured and the state says so."""
    target = leaf(leaf_names[-1])
    plant_foreign_radius(target)
    try:
        body = config_body(onFailure="continue")
        reply = ones.put_config(body)
        assert reply.status == 409, reply
        states = reply.leaf_states()
        assert states[target.hostname] == "failed", reply
        assert all(state == "applied" for name, state in states.items()
                   if name != target.hostname), reply

        config = ones.get_config().expect(200).data
        assert config["status"]["state"] == "partially_applied", config
        assert FOREIGN_SERVER in list(target.radius_servers()), \
            "the foreign server was removed: {}".format(target.radius_servers())
    finally:
        remove_foreign_radius(target)


def test_e2e_47_radius_vrf_not_on_the_switch(ones, clean_fabric, config_body):
    """E2E-47 — the leaf must have the VRF the RADIUS server is reached through."""
    reply = ones.put_config(config_body(radiusServer={"vrf": "nope"}))
    assert reply.status == 409, reply
    assert reply.code == "VRF_NOT_ON_SWITCH", reply
    ones.get_config().expect(404, "DOT1X_NOT_CONFIGURED")


# --------------------------------------------------------------------------- delete


@pytest.mark.smoke
def test_e2e_49_delete(ones, per_tenant_config, leaves):
    """E2E-49 — a delete takes every 802.1X line off every leaf."""
    ones.delete_config(if_match="*").expect(200)
    ones.get_config().expect(404, "DOT1X_NOT_CONFIGURED")
    for hostname, leaf in leaves.items():
        assert leaf.dot1x_lines() == [], "{} still has 802.1X".format(hostname)


def test_e2e_52_guard_order_with_tenants(ones, per_tenant_config, config_body, gpus_per_server):
    """E2E-52 — a replace still needs If-Match, and a dynamic tenant still blocks the delete."""
    ones.create_tenant(RED, max_gpus=gpus_per_server, allocation_mode="dynamic").expect(201)

    ones.put_config(config_body()).expect(428, "PRECONDITION_REQUIRED")
    ones.put_config(config_body(), if_match="*").expect(200)
    ones.delete_config(if_match="*").expect(409, "DYNAMIC_TENANTS_EXIST")


# --------------------------------------------------------------------------- webhook


class _Receiver(BaseHTTPRequestHandler):
    deliveries = []

    def do_POST(self):                                    # noqa: N802 - http.server's name
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode() if length else ""
        _Receiver.deliveries.append(body)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_e2e_50_webhook(ones, per_tenant_config, optional):
    """E2E-50 — an asynchronous job delivers its result once, as `fabric.dot1x`."""
    webhook = optional.get("webhook")
    if not webhook:
        pytest.skip("set optional.webhook in testbed.yaml to run the webhook case")

    _Receiver.deliveries = []
    server = HTTPServer(("0.0.0.0", webhook["port"]), _Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ones.patch_config({"preAuthLldp": "egress", "enableWebhook": True,
                           "webhookUrl": webhook["url"], "webhookEvents": ["fabric.dot1x"]},
                          if_match="*", prefer="respond-async").expect(202)
        assert wait_until(lambda: len(_Receiver.deliveries) >= 1, timeout=APPLY_TIMEOUT * 3), \
            "no webhook delivery arrived"
    finally:
        server.shutdown()

    assert len(_Receiver.deliveries) == 1, _Receiver.deliveries
    delivered = json.loads(_Receiver.deliveries[0])
    assert "fabric.dot1x" in json.dumps(delivered), delivered
