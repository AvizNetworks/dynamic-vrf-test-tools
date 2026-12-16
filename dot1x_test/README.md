# 802.1X dynamic tenant allocation — end-to-end suite

The pytest implementation of
[docs/dot1x-tenant-allocation/testplan.md](../docs/dot1x-tenant-allocation/testplan.md). Every test
is named after its case id (`E2E-20` is `test_e2e_20_…`), and each one checks the API answer and,
where it can, the state of the switch or the host.

This suite talks to a **real deployed fabric**. It creates tenants, allocates servers and pushes
configuration to the leaves. Do not point it at anything you care about.

## Install

```bash
cd dot1x_test
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
sudo apt-get install -y sshpass          # the leaves and hosts use password authentication
```

## Configure

```bash
cp testbed.yaml.example testbed.yaml     # names and addresses, no secrets
cp lab.env.example lab.env               # secrets; git-ignored, keep it chmod 600
$EDITOR testbed.yaml lab.env
. ./lab.env
```

`testbed.yaml` describes the fabric: the east-west leaves, the servers and their rails, and the
RADIUS server. `lab.env` holds the secrets, which never reach a log or a report:

| Variable | Meaning |
|---|---|
| `ONES_URL` | Base URL of ONES, e.g. `https://127.0.0.1:8443` |
| `ONES_TOKEN` or `ONES_TOKEN_FILE` | Token with `fabric.read`, `fabric.deploy` **and `fabric.tenancy`** |
| `ONES_TOKEN_READONLY` | Token with `fabric.read` only (for E2E-02, E2E-03) |
| `LEAF_USER`, `LEAF_PASSWORD` | Leaf login, also used for the NVUE REST API on port 8765 |
| `HOST_USER`, `HOST_PASSWORD` | GPU server login |
| `DOT1X_SHARED_SECRET` | RADIUS shared secret |
| `DOT1X_IDENTITY`, `DOT1X_PASSWORD` | Supplicant identity and password |
| `RADDB_DIR` | FreeRADIUS configuration tree |
| `RADIUS_OUTPUT_DIR` | Where `ones_radius_sync.py` writes; defaults to `$RADDB_DIR/ones-dot1x` |
| `RADIUS_RESTART_CMD` | Command that **restarts** FreeRADIUS — a reload is not enough (see below) |
| `RADIUS_STOP_CMD`, `RADIUS_START_CMD` | Used by the outage tests (3.9) |

Mint the token from the `jwtEncoder` field of `/app/certs/shared-common.json` inside the `ones-fm`
container. `fabric.tenancy` is easy to miss: the 802.1X endpoints do not need it, but creating a
tenant and allocating servers do.

## Check the bed before the first run

```bash
pytest -m readiness -v
```

That is testplan §1.1: the fabric is idle, a dry run returns a plan rather than
`409 UNSUPPORTED_NOS`, every leaf's NVUE API answers, every supplicant is up and every rail reaches
its gateway. If these fail, the bed is wrong and nothing else will mean anything.

## Run

```bash
pytest -m smoke                         # every build, about 15 minutes
pytest -m "not hardware and not slow"   # nightly
pytest                                  # before a release, on hardware
pytest --junitxml=dot1x-e2e.xml         # report for CI
pytest test_04_allocation.py -k e2e_25  # one case
```

Tests marked `hardware` and `manual` are skipped unless you pass `--run-hardware` / `--run-manual`.
Do not run the suite in parallel against one fabric.

## Layout

```
conftest.py              fixtures, markers, cleanup
testbed.yaml             addresses and names (no secrets)
lib/ones.py              REST client for ONES
lib/leaf.py              NVUE reads and `nv config show` snapshots of a leaf
lib/host.py              ping and supplicant control on a server
lib/radius.py            the sync script, restart, rule edits
lib/ssh.py               local or SSH command runner
lib/wait.py              wait_until(condition, timeout, interval)
test_01_validation.py …  one module per testplan section 3.1 … 3.10
```

## Things that will bite you

- **A reload of FreeRADIUS is not enough.** The rules live in a file pulled in by `$INCLUDE`, so a
  `SIGHUP` keeps serving the previous rules from memory. `RADIUS_RESTART_CMD` must restart it.
- **The generated files are mode `0640`** because they hold the shared secret. The FreeRADIUS user
  must be in the owning group, or the server dies at its *next* restart, not at sync time.
- **Ping the host's own rail gateway with `-I <dev>`.** On a rail-optimised fabric a rail on one
  spine plane cannot reach a leaf on the other; a ping without `-I` leaves by whichever rail holds
  the route. Neither is a result.
- **A released port stays reachable on its `/31`.** The Day-0 underlay address is not part of this
  feature; after a release the port is back in the default VRF where that address still terminates.
  Assert reachability *inside the tenant VRF*.
- **A `unallocated_bound` session row has no `tenantName` and no `expectedVrf`.** Never index them
  unconditionally.
- **Cleanup order**: release servers, then delete tenants (`409 GPUS_ALLOCATED` otherwise), then the
  configuration, then empty the RADIUS rules by hand — after `DELETE /dot1x/config` the export is
  `404` and the sync script will not clean up.
- **A tenant lifecycle leaves three `nv set vrf default router bgp … state disabled` lines per
  leaf** behind, from the pre-existing static tenant path. Compare 802.1X lines, not whole configs.
- **There are two allocation entry points, and which one applies depends on the fabric** (GFX-6881,
  master commit `14614552`):
  - `PATCH /fabrics/{f}/tenants/{t}` attaches a **whole server**. On an ONES-controlled fabric it
    claims every east-west port, so a `shared` server is refused (`SHARED_SERVER_NOT_SUPPORTED`).
    On an externally managed fabric it touches no east-west port at all, and only a running job
    is refused.
  - `POST /fabrics/{f}/tenants/{t}/gpuAllocations` places **one GPU port at a time**, for
    externally managed fabrics only — an ONES-controlled fabric answers
    `FABRIC_NOT_EXTERNALLY_MANAGED`. Each port has one tenant, so servers here **may** be shared.
    Body: `{"suid": {"<su>": {"<server>": {"gpus": [...]}}}, "gpuAction": "ADD"|"DELETE"}`
    (`operation` is accepted as an alias). Use `Ones.allocate_gpus` / `Ones.release_gpus`.
- **`FABRIC_NOT_ONES_CONTROLLED` was renamed to `EW_NOT_TENANT_AWARE`.** The gate no longer asks
  who owns the fabric but whether ONES puts tenants on its east-west GPU ports
  (`SpectrumConfigUtil.configuresEwTenantPorts`): an externally managed fabric must opt in with
  `ewTenantAware=true`, an ONES-controlled one opts out with `ewTenantAware=false`. An externally
  managed fabric is therefore **supported** now, where it used to be refused outright.
