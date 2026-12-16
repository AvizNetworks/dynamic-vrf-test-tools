"""Testplan 3.7 — the RADIUS export and the sync script (E2E-90 … E2E-9A).

Two things about the script shape these tests:

  * FreeRADIUS must be **restarted**, not reloaded — the rules come in through `$INCLUDE`, and a
    SIGHUP re-reads only the files FreeRADIUS tracks, so a withdrawn rule keeps being served.
  * it writes mode `0640`, correctly, because the files hold the shared secret; the suite fixes
    the group-readable bit so a missed group ownership does not look like a feature failure.
"""

import pytest

from conftest import BIND_TIMEOUT, STATIC
from lib.wait import wait_until


@pytest.mark.smoke
def test_e2e_90_content(bound_tenant, ones, server, leaf_names, tenant_gpus, shared_secret):
    """E2E-90 — every leaf as a client, one mapping per dynamic port, nothing for a static one."""
    static_host = server("S2")
    ones.create_tenant(STATIC, max_gpus=tenant_gpus, allocation_mode="static").expect(201)
    ones.allocate(STATIC, [static_host.name]).expect(200)

    reply = ones.radius_export().expect(200)
    export = reply.data

    assert export["vendor"]["id"] == 5703, export["vendor"]
    assert export["vendor"]["attributeId"] == 2, export["vendor"]

    clients = {client["hostname"]: client for client in export["clients"]}
    assert sorted(clients) == sorted(leaf_names), clients
    for name, client in clients.items():
        assert client["nasIdentifier"] == name, client
        assert client["nasIpAddress"], client

    mappings = export["portMappings"]
    assert len(mappings) == len(bound_tenant.rails), mappings
    for mapping in mappings:
        assert mapping["tenantName"] == bound_tenant.tenant, mapping
        assert mapping["vrfName"] == bound_tenant.vrf, mapping
        assert mapping["serverName"] == bound_tenant.host.name, mapping
    assert not [m for m in mappings if m["tenantName"] == STATIC], \
        "a static tenant's ports are in the export"
    assert shared_secret not in reply.text


def test_e2e_91_etag(bound_tenant, ones):
    """E2E-91 — an unchanged export is 304 with no body."""
    first = ones.radius_export().expect(200)
    assert first.etag, "the export has no ETag"
    again = ones.radius_export(if_none_match=first.etag)
    assert again.status == 304, again
    assert not again.text.strip(), "304 came back with a body"


def test_e2e_92_etag_follows_allocations(dynamic_tenant, ones, server):
    """E2E-92 — allocate and release each move the ETag, so a poller notices."""
    host = server("S1")
    empty = ones.radius_export().expect(200).etag

    ones.allocate(dynamic_tenant, [host.name]).expect(200)
    allocated = ones.radius_export().expect(200).etag
    assert allocated != empty, "the ETag did not change on an allocation"

    ones.release(dynamic_tenant, [host.name]).expect(200)
    released = ones.radius_export().expect(200).etag
    assert released != allocated, "the ETag did not change on a release"


def test_e2e_93_freeradius_format(bound_tenant, ones, shared_secret):
    """E2E-93 — three files in one document, with placeholders where ONES has no value."""
    reply = ones.radius_export(fmt="freeradius").expect(200)
    assert reply.headers.get("Content-Type", "").startswith("text/plain"), dict(reply.headers)

    text = reply.text
    for name in ("dictionary.nvidia", "clients.conf", "authorize"):
        assert "# ==== file: {} ====".format(name) in text, name
    for placeholder in ("@SHARED_SECRET@", "@IDENTITY@", "@PASSWORD@"):
        assert placeholder in text, placeholder
    assert shared_secret not in text, "the real secret is in the rendered files"


def test_e2e_94_unknown_format(bound_tenant, ones):
    """E2E-94 — an unknown format is a validation error, not an empty answer."""
    ones.radius_export(fmt="xml").expect(400, "VALIDATION_FAILED")


def test_e2e_95_script_dry_run(bound_tenant, radius):
    """E2E-95 — a dry run reports what would change and writes nothing."""
    radius.clear()
    before = radius.rules()
    result = radius.sync(dry_run=True, restart=False)
    result.expect_ok()
    assert radius.wrote_something(result), result.output
    assert radius.rules() == before, "a dry run wrote the rules file"


def test_e2e_96_script_run_and_repeat(bound_tenant, radius):
    """E2E-96 — the first run writes and restarts, the second does neither."""
    radius.clear()
    first = radius.sync(restart=True)
    first.expect_ok()
    assert radius.wrote_something(first), first.output
    assert "restarted" in first.output.lower(), first.output
    radius.make_readable()

    second = radius.sync(restart=True)
    second.expect_ok()
    assert radius.no_change(second), second.output
    assert "restarted" not in second.output.lower(), \
        "the second run restarted FreeRADIUS although nothing changed"


def test_e2e_97_script_repairs_an_edited_file(bound_tenant, radius):
    """E2E-97 — the file is restored even though ONES answers 304: the script compares content."""
    radius.apply()
    good = radius.rules()
    assert "NAS-Port-Id" in good, good

    radius.write(radius.rules_file, "# someone edited this by hand\n")
    result = radius.sync(restart=False)
    result.expect_ok()
    assert radius.rules() == good, "the edited rules file was not restored"


def test_e2e_98_script_clients_file(bound_tenant, radius, ones, leaf_names):
    """E2E-98 — the generated clients file is what FreeRADIUS actually runs with."""
    radius.apply()
    clients = radius.read(radius.clients_file)
    export = ones.radius_export().data
    for client in export["clients"]:
        assert client["nasIpAddress"] in clients, \
            "{} is missing from the clients file".format(client["hostname"])
    assert len(leaf_names) == len(export["clients"])

    radius.restart()
    assert wait_until(lambda: ones.all_bound(tenant=bound_tenant.tenant,
                                             expected_count=len(bound_tenant.rails)),
                      timeout=BIND_TIMEOUT), \
        "hosts did not bind against the generated clients file"


def test_e2e_99_no_secret_leaves_ones(bound_tenant, ones, radius, shared_secret):
    """E2E-99 — the secret is in no answer of any endpoint, and in no log the runner can read."""
    answers = [ones.get_config(), ones.sessions_reply(), ones.drift(),
               ones.radius_export(), ones.radius_export(fmt="freeradius"),
               ones.get_tenant(bound_tenant.tenant)]
    for reply in answers:
        assert shared_secret not in reply.text, "the secret came back from {}".format(reply)

    logs = radius.runner.run("docker logs ones-fm --since 30m 2>&1 | tail -n 4000", timeout=120)
    if logs.ok and logs.stdout.strip():
        assert shared_secret not in logs.stdout, "the secret is in the ONES log"


@pytest.mark.changes_radius
def test_e2e_9a_withdrawn_rule_stops_authorising(bound_tenant, ones, radius, leaf):
    """E2E-9A — the case a reload would hide: after a release the port must stop authorising."""
    host = bound_tenant.host
    before = len(ones.port_mappings())
    assert before == len(host.rails), ones.port_mappings()

    ones.release(bound_tenant.tenant, [host.name]).expect(200)
    assert ones.port_mappings() == [], "the released ports are still in the export"

    radius.apply()
    assert radius.rule_count() == 0, radius.rules()

    rail = host.rails[0]
    this_leaf = leaf(rail["leaf"])
    assert wait_until(lambda: not this_leaf.port_authorized(rail["port"]), timeout=90), \
        "the released port is still authorized after the rule was withdrawn"
    assert host.cannot_ping(rail["gateway"], rail["dev"])
