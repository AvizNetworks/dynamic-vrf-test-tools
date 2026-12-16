"""Testplan 3.10 — compatibility (E2E-130 … E2E-133).

A fabric with no 802.1X configuration must behave exactly as it did before the feature existed,
and a fabric the feature cannot support must be refused with a reason rather than half
configured.
"""

import pytest

from conftest import STATIC
from lib.ones import Ones


@pytest.mark.smoke
def test_e2e_130_no_configuration(ones, clean_fabric, leaves, server, tenant_gpus):
    """E2E-130 — the old path, untouched: a static tenant, its VRF on the ports, no 802.1X."""
    host = server("S1")
    ones.create_tenant(STATIC, max_gpus=tenant_gpus).expect(201)

    detail = ones.tenant_detail(STATIC)
    assert (detail.get("allocationMode") or detail.get("allocation_mode")) == "static", detail

    ones.allocate(STATIC, [host.name]).expect(200)
    vrf = "Vrf" + STATIC
    for rail in host.rails:
        leaf = leaves[rail["leaf"]]
        assert leaf.port_vrf(rail["port"]) == vrf, \
            "{} {} is not in {}".format(rail["leaf"], rail["port"], vrf)
        assert not leaf.port_has_dot1x(rail["port"]), \
            "802.1X appeared without a configuration"
    assert host.reaches_all_gateways()

    for hostname, leaf in leaves.items():
        assert not leaf.dot1x_lines(), "{} has 802.1X lines: {}".format(hostname,
                                                                       leaf.dot1x_lines())

    ones.release(STATIC, [host.name]).expect(200)
    for rail in host.rails:
        assert leaves[rail["leaf"]].port_vrf(rail["port"]) != vrf


@pytest.mark.manual
def test_e2e_131_upgrade():
    """E2E-131 — upgrading a database that already has tenants: every one of them is static."""
    pytest.skip("upgrade a database that has tenants and check allocation_mode; testplan 3.10")


def test_e2e_132_unsupported_nos(ones, clean_fabric, config_body, optional):
    """E2E-132 — a leaf below Cumulus 5.18 is named, and nothing is configured."""
    fabric = optional.get("old_nos_fabric")
    if not fabric:
        pytest.skip("testbed.yaml has no optional.old_nos_fabric")

    other = Ones(ones.base_url, ones.token, fabric)
    reply = other.put_config(config_body(), dry_run=True)
    reply.expect(409, "UNSUPPORTED_NOS")
    assert reply.details, "the refusal does not name the leaf: {}".format(reply)
    assert any(detail.get("hostname") for detail in reply.details), reply.details


def test_e2e_133_unsupported_fabric_types(ones, config_body, optional):
    """E2E-133 — a fabric whose east-west ports ONES does not put tenants on, and one that was
    never deployed.

    GFX-6881 changed what the first half means. Being externally controlled is no longer the
    refusal on its own: what 802.1X needs is a tenant VRF on the east-west GPU ports, so the gate
    now asks `configuresEwTenantPorts` and answers `EW_NOT_TENANT_AWARE`. Two different fabrics
    fail it — an externally managed one that did not opt in (`ewTenantAware` null or false) and an
    ONES-controlled one that opted out (`ewTenantAware` false) — and `not_ones_controlled_fabric`
    is only the first of them, so the key is named for the condition now.
    """
    expectations = [("ew_not_tenant_aware_fabric", "EW_NOT_TENANT_AWARE"),
                    ("not_deployed_fabric", "FABRIC_NOT_DEPLOYED")]
    configured = [(key, code) for key, code in expectations if optional.get(key)]
    if not configured:
        pytest.skip("testbed.yaml has neither optional.ew_not_tenant_aware_fabric nor "
                    "optional.not_deployed_fabric")

    for key, code in configured:
        other = Ones(ones.base_url, ones.token, optional[key])
        other.put_config(config_body(), dry_run=True).expect(409, code)


def test_e2e_134_externally_managed_fabric_is_supported(ones, config_body, optional):
    """E2E-134 — GFX-6881: an externally managed fabric that IS east-west tenant-aware is now
    configurable, where it used to be refused outright.

    The dry run is the whole assertion: it must get past the fabric gate. Anything it then
    reports is about that bed's leaves, not about the fabric's kind.
    """
    fabric = optional.get("ew_tenant_aware_external_fabric")
    if not fabric:
        pytest.skip("testbed.yaml has no optional.ew_tenant_aware_external_fabric "
                    "(an externally managed fabric with ewTenantAware=true)")

    other = Ones(ones.base_url, ones.token, fabric)
    reply = other.put_config(config_body(), dry_run=True)
    assert reply.code not in ("EW_NOT_TENANT_AWARE", "FABRIC_NOT_ONES_CONTROLLED"), (
        "an externally managed, E-W tenant-aware fabric was refused by the fabric gate:\n"
        "{}".format(reply))
