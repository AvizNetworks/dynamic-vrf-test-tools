"""Testplan 1.1 — is the test bed sound?

These are not feature tests. They check the things that, when wrong, make every other failure
unreadable: a fabric that is not idle, a leaf whose NVUE API is not serving, a supplicant that is
not running. Run them first on a new bed:

    pytest -m readiness -v
"""

import json

import pytest

pytestmark = pytest.mark.readiness


def test_bed_fabric_is_idle(ones, clean_fabric):
    """No 802.1X configuration and no test tenants to start from."""
    ones.get_config().expect(404, "DOT1X_NOT_CONFIGURED")
    left = [name for name in ones.tenant_names() if name and name.startswith("t1x")]
    assert left == [], "test tenants left over from an earlier run: {}".format(left)


def test_bed_dry_run_returns_a_plan(ones, config_body, testbed, clean_fabric):
    """A dry run must plan one entry per east-west leaf.

    `409 UNSUPPORTED_NOS` here means the fabric's `devicefacts.nos` was never populated at
    deployment. That is the bed, not the suite: nothing else will run until it is fixed.
    """
    reply = ones.put_config(config_body(), dry_run=True)
    assert reply.code != "UNSUPPORTED_NOS", (
        "the NOS gate refused the leaves; devicefacts.nos was not populated at deployment:\n"
        "{}".format(reply))
    reply.expect(200)
    planned = {entry["hostname"] for entry in reply.data["plan"]}
    expected = {leaf["hostname"] for leaf in testbed["leaves"]}
    assert planned == expected, "plan covers {}, testbed.yaml says {}".format(planned, expected)


def test_bed_nvue_api_is_serving(leaves):
    """A healthy leaf answers 401 to an unauthenticated read of /nvue_v1/.

    Anything else — a refused connection above all — means nvued's generated nginx files are
    empty. `nvued`, `nginx` and `nginx -t` all still look healthy when that happens.
    """
    status = {name: leaf.api_status() for name, leaf in leaves.items()}
    assert all(code == 401 for code in status.values()), \
        "NVUE API not serving on every leaf: {}".format(status)


def test_bed_leaf_ssh_works(leaves):
    """`nv config show` must work: it is the only reliable evidence of what ONES pushed."""
    for name, leaf in leaves.items():
        lines = leaf.config_lines()
        assert len(lines) > 50, "{} returned {} configuration lines".format(name, len(lines))


def test_bed_supplicants_are_running(servers):
    """Every rail of every server must have a supplicant, or binding will never happen."""
    missing = []
    for key, host in servers.items():
        for rail in host.rails:
            if not host.supplicant_running(rail["dev"]):
                missing.append("{} {}".format(key, rail["dev"]))
    assert not missing, "no supplicant on: {}".format(missing)


def test_bed_radius_is_usable(radius):
    """The script's output directory exists and the restart command works."""
    assert radius.runner.run("test -d {}".format(radius.output_dir)).ok, \
        "{} does not exist; set RADDB_DIR or RADIUS_OUTPUT_DIR".format(radius.output_dir)
    assert radius.restart_command, "set RADIUS_RESTART_CMD — a reload does not apply rule changes"
    assert radius.restart().ok, "the restart command failed"


def test_bed_secrets_are_not_in_testbed_yaml(testbed):
    """testbed.yaml is committed; secrets belong in lab.env."""
    text = json.dumps(testbed).lower()
    for word in ("password", "secret"):
        assert word not in text, "testbed.yaml looks like it holds a {}".format(word)
