"""Testplan 3.1 — validation and permissions (E2E-01 … E2E-17).

No switch is contacted by these tests: everything is either refused before the pre-flight, or run
with `dry_run=true`. The fabric is emptied once for the module rather than per test, because none
of these cases leaves anything behind.
"""

import json

import pytest

from conftest import _cleanup
from lib.ones import Ones, planned_ports

# Ranges from Dot1xRequestParser; the ONES field path is what `data.details` must name.
RANGES = [
    ("radiusServer.authPort", 1, 65535),
    # Both ports run to 65535. The pair must differ, but the defaults are 1812 and 1813, so a
    # probe at either end never collides; E2E-12 covers the equality rule on its own.
    ("radiusServer.acctPort", 1, 65535),
    ("reauthenticationInterval", 0, 86640),
    ("txIdentityRequest.delay", 1, 60),
    ("txIdentityRequest.interval", 1, 3600),
]

READ_ONLY_FIELDS = ["version", "status", "tenantCount", "dynamicTenantCount", "dynamicVrf",
                    "nasIpAddress", "nasIdentifier", "priority", "sharedSecretSet"]

WARNING_CODES = {"REAUTH_DISABLED", "SESSIONS_DROP_ON_RADIUS_OUTAGE",
                 "NO_UNSOLICITED_IDENTITY_REQUEST", "LLDP_BLOCKED_PRE_AUTH"}


@pytest.fixture(scope="module", autouse=True)
def empty_fabric(ones, radius, server_names, leaves):
    """One cleanup for the whole module: no case here stores anything."""
    _cleanup(ones, radius, server_names, leaves)
    yield
    _cleanup(ones, radius, server_names, leaves)


def nested(body, path, value):
    """Sets `radiusServer.authPort` style paths on a body, creating the object if needed."""
    parts = path.split(".")
    target = body
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = value
    return body


# --------------------------------------------------------------------------- permissions


def test_e2e_01_invalid_token(ones_bad_token):
    """E2E-01 — a bad token is refused before anything else."""
    assert ones_bad_token.get_config().status == 401


def test_e2e_02_readonly_token_cannot_write(ones_readonly, config_body):
    """E2E-02 — fabric.read alone may not configure 802.1X."""
    assert ones_readonly.put_config(config_body()).status == 403


def test_e2e_03_readonly_token_can_read(ones_readonly):
    """E2E-03 — and it may read: 404, not 403, when there is no configuration."""
    ones_readonly.get_config().expect(404, "DOT1X_NOT_CONFIGURED")


def test_e2e_04_unknown_fabric(ones):
    """E2E-04 — an unknown fabric is 404 NOT_FOUND, not a 500."""
    other = Ones(ones.base_url, ones.token, "nope-no-such-fabric")
    reply = other.get_config()
    assert reply.status == 404, reply
    assert reply.code in ("NOT_FOUND", None), reply


# --------------------------------------------------------------------------- no configuration


def test_e2e_05_every_endpoint_without_a_configuration(ones, config_body):
    """E2E-05 — reads and writes alike answer 404 DOT1X_NOT_CONFIGURED."""
    for name, reply in [
        ("sessions", ones.sessions_reply()),
        ("drift", ones.drift()),
        ("radius-export", ones.radius_export()),
        ("patch", ones.patch_config({"preAuthLldp": "none"}, if_match="*")),
        ("delete", ones.delete_config(if_match="*")),
        ("sync", ones.sync_config()),
    ]:
        assert reply.status == 404, "{}: {}".format(name, reply)
        assert reply.code == "DOT1X_NOT_CONFIGURED", "{}: {}".format(name, reply)


# --------------------------------------------------------------------------- the body


def test_e2e_06_every_invalid_field_in_one_answer(ones, config_body, shared_secret):
    """E2E-06 — one answer names all five faults, not just the first."""
    body = config_body(scope="sideways", unknownField=1)
    body["radiusServer"] = {"address": "999.1.1.1", "sharedSecret": "", "authPort": 0}
    reply = ones.put_config(body, dry_run=True).expect(400, "VALIDATION_FAILED")
    named = set(reply.fields)
    for field in ("scope", "unknownField", "radiusServer.address",
                  "radiusServer.sharedSecret", "radiusServer.authPort"):
        assert field in named, "{} is not in {}: {}".format(field, named, reply)
    assert shared_secret not in json.dumps(reply.body or {})


@pytest.mark.parametrize("field,low,high", RANGES, ids=[r[0] for r in RANGES])
def test_e2e_07_field_ranges(ones, config_body, field, low, high):
    """E2E-07 — the lowest and highest valid values pass; one step outside each fails."""
    for value in (low, high):
        reply = ones.put_config(nested(config_body(), field, value), dry_run=True)
        assert reply.status == 200, "{}={} should be valid:\n{}".format(field, value, reply)
    for value in (low - 1, high + 1):
        reply = ones.put_config(nested(config_body(), field, value), dry_run=True)
        reply.expect(400, "VALIDATION_FAILED")
        assert field in reply.fields, "{}={} must name the field: {}".format(field, value, reply)


def test_e2e_07_shared_secret_length(ones, config_body):
    """E2E-07 — the secret is 1 to 256 characters, and is never echoed back."""
    ones.put_config(config_body(radiusServer={"sharedSecret": "x" * 256}),
                    dry_run=True).expect(200)
    for bad in ("", "x" * 257):
        reply = ones.put_config(config_body(radiusServer={"sharedSecret": bad}), dry_run=True)
        reply.expect(400, "VALIDATION_FAILED")
        assert "radiusServer.sharedSecret" in reply.fields, reply
        assert bad == "" or bad not in json.dumps(reply.body), "the secret was echoed back"


def test_e2e_07_vrf_name(ones, config_body):
    """E2E-07 — the RADIUS VRF is 1 to 16 characters of [A-Za-z0-9_.-]."""
    for bad in ("", "x" * 17, "bad vrf", "vrf/1"):
        reply = ones.put_config(config_body(radiusServer={"vrf": bad}), dry_run=True)
        reply.expect(400, "VALIDATION_FAILED")
        assert "radiusServer.vrf" in reply.fields, reply


@pytest.mark.parametrize("address", ["0.1.2.3", "127.0.0.1", "224.0.0.5", "255.255.255.255",
                                     "10.0.0.256", "not-an-address"])
def test_e2e_07_radius_address_must_be_unicast_ipv4(ones, config_body, address):
    """E2E-07 — 0/8, 127/8 and anything from 224 up are not RADIUS servers."""
    reply = ones.put_config(config_body(radiusServer={"address": address}), dry_run=True)
    reply.expect(400, "VALIDATION_FAILED")
    assert "radiusServer.address" in reply.fields, reply


def test_e2e_07_pre_auth_lldp_values(ones, config_body):
    """E2E-07 — preAuthLldp is one of none, ingress, egress, both."""
    for good in ("none", "ingress", "egress", "both"):
        ones.put_config(config_body(preAuthLldp=good), dry_run=True).expect(200)
    reply = ones.put_config(config_body(preAuthLldp="sometimes"), dry_run=True)
    reply.expect(400, "VALIDATION_FAILED")
    assert "preAuthLldp" in reply.fields, reply


@pytest.mark.parametrize("field,value", [
    ("reauthenticationInterval", "60"),
    ("reauthenticationInterval", 60.0),
    ("reauthenticationInterval", True),
    ("reauthTimeoutIgnore", "true"),
    ("txIdentityRequest.enabled", 1),
    ("txIdentityRequest.delay", "1"),
    ("preAuthLldp", 1),
    ("radiusServer.address", 101010),
])
def test_e2e_08_wrong_types(ones, config_body, field, value):
    """E2E-08 — only real JSON integers, booleans and strings are accepted."""
    reply = ones.put_config(nested(config_body(), field, value), dry_run=True)
    reply.expect(400, "VALIDATION_FAILED")
    assert field in reply.fields, "{}={!r} must name the field: {}".format(field, value, reply)


def test_e2e_09_one_radius_server_only(ones, config_body, shared_secret, testbed):
    """E2E-09 — a fabric has one RADIUS server: no array, no `radiusServers`."""
    server = {"address": testbed["radius"]["address"], "sharedSecret": shared_secret}

    as_array = config_body()
    as_array["radiusServer"] = [server]
    ones.put_config(as_array, dry_run=True).expect(400)

    plural = config_body()
    plural["radiusServers"] = [server]
    reply = ones.put_config(plural, dry_run=True).expect(400, "VALIDATION_FAILED")
    assert "radiusServers" in reply.fields, reply


@pytest.mark.parametrize("field", READ_ONLY_FIELDS)
def test_e2e_10_read_only_fields_refused(ones, config_body, field):
    """E2E-10 — a field ONES sets itself is refused with the read-only message."""
    reply = ones.put_config(config_body(**{field: 1}), dry_run=True)
    reply.expect(400, "VALIDATION_FAILED")
    assert field in reply.fields, reply
    reason = " ".join(d.get("reason", "") for d in reply.details if d.get("field") == field)
    assert "cannot be sent" in reason or "set by ONES" in reason, \
        "{} must say it is read-only, not that it is unknown: {}".format(field, reason)


def test_e2e_11_radius_address_may_not_be_a_leaf(ones, config_body, testbed):
    """E2E-11 — a leaf cannot be its own RADIUS server."""
    reply = ones.put_config(
        config_body(radiusServer={"address": testbed["leaves"][0]["mgmt"]}), dry_run=True)
    reply.expect(400, "VALIDATION_FAILED")
    assert "radiusServer.address" in reply.fields, reply


def test_e2e_12_auth_port_equals_acct_port(ones, config_body):
    """E2E-12 — authentication and accounting cannot share a port."""
    reply = ones.put_config(
        config_body(radiusServer={"authPort": 1812, "acctPort": 1812}), dry_run=True)
    reply.expect(400, "VALIDATION_FAILED")
    assert any("acctPort" in field for field in reply.fields), reply


@pytest.mark.parametrize("field,value", [("scope", "perTenant"),
                                         ("scope", "fabricWide"),
                                         ("defaultAllocationMode", "static")])
def test_e2e_13_retired_fields_are_refused(ones, config_body, field, value):
    """E2E-13 — scope and defaultAllocationMode left the API; both are now unknown fields."""
    reply = ones.put_config(config_body(**{field: value}), dry_run=True)
    reply.expect(400, "VALIDATION_FAILED")
    assert field in reply.fields, reply
    reason = " ".join(d.get("reason", "") for d in reply.details if d.get("field") == field)
    assert "not a known field" in reason, reason




# --------------------------------------------------------------------------- dry runs


def test_e2e_14_dry_run_per_tenant(ones, config_body, testbed, shared_secret):
    """E2E-14 — a plan per leaf, no interface work, no secret, and nothing stored."""
    reply = ones.put_config(config_body(), dry_run=True).expect(200)
    plan = reply.data["plan"]
    assert {entry["hostname"] for entry in plan} == \
        {leaf["hostname"] for leaf in testbed["leaves"]}, reply
    assert reply.data.get("job") is None, "a dry run must not run a job"

    for entry in plan:
        for operation in entry["operations"]:
            assert not operation["path"].startswith("/interface"), \
                "per-tenant scope touches no port until one is allocated: {}".format(operation)

    answer = json.dumps(reply.body)
    assert shared_secret not in answer, "the shared secret is in the plan"
    ones.get_config().expect(404, "DOT1X_NOT_CONFIGURED")


def test_e2e_16_warnings(ones, config_body):
    """E2E-16 — the four settings that weaken the feature each return their warning."""
    reply = ones.put_config(config_body(
        reauthenticationInterval=0,
        reauthTimeoutIgnore=False,
        txIdentityRequest={"enabled": False},
        preAuthLldp="none"), dry_run=True).expect(200)
    assert set(reply.warning_codes) == WARNING_CODES, reply
    for warning in reply.warnings:
        assert warning.get("field") and warning.get("message"), warning


def test_e2e_17_body_is_not_json(ones):
    """E2E-17 — a body that is not JSON is a 400, not a 500."""
    reply = ones.request("PUT", ones.CONFIG, raw_body="this is not json",
                         params={"dry_run": "true"})
    assert reply.status == 400, reply
