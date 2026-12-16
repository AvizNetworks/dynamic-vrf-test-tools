"""Testplan 3.3 — tenant allocation mode (E2E-60 … E2E-69).

The table of API.md 4.1 is the specification: what a tenant's mode becomes, given the fabric's
802.1X configuration and what the request asked for.
"""

import pytest

from conftest import BLUE, GREEN, RED, STATIC
from lib.leaf import Outage


def mode_of(ones, name):
    detail = ones.tenant_detail(name)
    return detail.get("allocationMode")


# --------------------------------------------------------------------------- the mode table


def test_e2e_60_dynamic_without_a_configuration(ones, clean_fabric, gpus_per_server):
    """E2E-60 — a dynamic tenant needs 802.1X on the fabric first."""
    ones.create_tenant(RED, max_gpus=gpus_per_server, allocation_mode="dynamic") \
        .expect(409, "DOT1X_NOT_CONFIGURED")


@pytest.mark.parametrize("asked,expected", [
    (None, "static"),
    ("static", "static"),
])
def test_e2e_61_no_configuration(ones, clean_fabric, gpus_per_server, asked, expected):
    """E2E-61 — with no configuration a fabric behaves as it did before the feature."""
    ones.create_tenant(RED, max_gpus=gpus_per_server, allocation_mode=asked).expect(201)
    assert mode_of(ones, RED) == expected


@pytest.mark.parametrize("asked,expected", [
    (None, "static"),            # a tenant that names no mode is static
    ("static", "static"),
    ("dynamic", "dynamic"),
])
def test_e2e_61_per_tenant_applied(ones, per_tenant_config, gpus_per_server, asked, expected):
    """E2E-61 — the tenant gets the mode it asks for, and static when it asks for none."""
    ones.create_tenant(RED, max_gpus=gpus_per_server, allocation_mode=asked).expect(201)
    assert mode_of(ones, RED) == expected


@pytest.mark.parametrize("value", ["auto", 1, "", "Dynamic "])
def test_e2e_62_invalid_allocation_mode(ones, per_tenant_config, gpus_per_server, value):
    """E2E-62 — anything that is not `static` or `dynamic` is a 400."""
    ones.create_tenant(RED, max_gpus=gpus_per_server, allocation_mode=value).expect(400)


def test_e2e_63_tenant_read(ones, dynamic_tenant):
    """E2E-63 — a tenant reports its mode and the VRF its ports must land in."""
    detail = ones.tenant_detail(dynamic_tenant)
    assert detail["allocationMode"] == "dynamic", detail
    assert detail["vrfName"] == "Vrf" + dynamic_tenant, detail


def test_e2e_64_static_and_dynamic_tenants_side_by_side(ones, per_tenant_config,
                                                        gpus_per_server):
    """E2E-64 — the fabric has no default of its own; each tenant keeps the mode it was given."""
    ones.create_tenant(STATIC, max_gpus=gpus_per_server).expect(201)
    ones.create_tenant(BLUE, max_gpus=gpus_per_server, allocation_mode="dynamic").expect(201)
    # The fabric-level default is gone from the API.
    ones.patch_config({"defaultAllocationMode": "dynamic"}, if_match="*") \
        .expect(400, "VALIDATION_FAILED")

    assert mode_of(ones, STATIC) == "static"
    assert mode_of(ones, BLUE) == "dynamic"


# --------------------------------------------------------------------------- mode changes


def test_e2e_65_mode_change_on_an_empty_tenant(ones, per_tenant_config, gpus_per_server):
    """E2E-65 — with no servers allocated the mode is just a database field."""
    ones.create_tenant(STATIC, max_gpus=gpus_per_server, allocation_mode="static").expect(201)
    ones.set_allocation_mode(STATIC, "dynamic").expect(200)
    assert mode_of(ones, STATIC) == "dynamic"


def test_e2e_66_mode_change_with_servers(ones, bound_tenant):
    """E2E-66 — a tenant holding servers cannot change mode under them."""
    ones.set_allocation_mode(bound_tenant.tenant, "static") \
        .expect(409, "TENANT_HAS_ALLOCATED_SERVERS")


def test_e2e_67_mode_change_on_an_unknown_tenant(ones, per_tenant_config):
    """E2E-67 — an unknown tenant is a 404."""
    assert ones.set_allocation_mode(GREEN, "dynamic").status == 404


def test_e2e_69_mode_change_back_to_static(ones, bound_tenant, gpus_per_server):
    """E2E-69 — a tenant goes back to static once its servers are released."""
    ones.set_allocation_mode(bound_tenant.tenant, "static") \
        .expect(409, "TENANT_HAS_ALLOCATED_SERVERS")

    ones.release(bound_tenant.tenant, [bound_tenant.host.name]).expect(200)
    ones.set_allocation_mode(bound_tenant.tenant, "static").expect(200)
    assert mode_of(ones, bound_tenant.tenant) == "static"


# --------------------------------------------------------------------------- not applied


@pytest.mark.leaf_outage
def test_e2e_68_not_fully_applied(ones, clean_fabric, config_body, leaf, leaf_names,
                                  gpus_per_server):
    """E2E-68 — while the configuration is not on every leaf, only static tenants may be made.

    `partially_applied` is produced the way an operator would meet it: one leaf unreachable
    during a create that was told to carry on.
    """
    with Outage(leaf(leaf_names[-1])):
        reply = ones.put_config(config_body(onFailure="continue"))
        assert reply.status in (409, 502), reply
        state = ones.get_config().expect(200).data["status"]["state"]
        assert state == "partially_applied", "the fabric is {}, not partially_applied".format(state)

        ones.create_tenant(RED, max_gpus=gpus_per_server, allocation_mode="dynamic") \
            .expect(409, "DOT1X_NOT_APPLIED")
        ones.create_tenant(STATIC, max_gpus=gpus_per_server, allocation_mode="static") \
            .expect(201)
