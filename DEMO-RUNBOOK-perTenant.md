# Demo runbook — 802.1X dynamic tenant allocation (`perTenant` scope)

Fabric **`hgxfab`** · tenant **`red`** · server **`hgx-su00-h00`**.

Every command is written out in full and is copy-pasteable. The only variable is `$TOKEN`.

Reference: [API.md](API.md) · Design: [HLD.md](HLD.md) · Evidence: [api-test-phase7.md](api-test-phase7.md)

> **About the outputs.** Section 2 and step 4.1 were captured on `hgxfab` on 2026-12-10.
> The rest are from the `fab_8dec` run on 2026-12-08 with names and addresses mapped to `hgxfab`.
> Status codes, JSON shapes and config lines are real; MAC addresses, session IDs and NVUE
> revision numbers will differ on the day.

---

## 1. Setup

### 1.1 The one pair you watch

The fabric has 4 leaves and 3 hosts. Allocating one server touches **all 4 leaves**, but you only
need to watch **one leaf–host pair** to tell the whole story:

```
host hgx-su00-h00          leaf leaf-su00-r0
192.168.122.8              192.168.122.5
    ens4  172.16.0.0/31 ────────── swp1  172.16.0.1/31
```

`172.16.0.0/31` is a point-to-point link: the ping target `172.16.0.1` is the leaf's own address on
the other end of that single cable. One hop, no routing, no BGP — so if it fails, the port is the
only possible cause.

Open two terminals and leave them open for the whole demo:

```bash
ssh cumulus@192.168.122.5      # the leaf   — password: YourPaSsWoRd1$
ssh ubuntu@192.168.122.8       # the host   — password: ubuntu
```

Everything else runs on this VM (`10.4.5.129`).

### 1.2 The rest of the fabric, for reference

| Leaf | Mgmt IP | Ports used by `hgx-su00-h00` |
|---|---|---|
| **`leaf-su00-r0`** | **192.168.122.5** | **`swp1`**, `swp2` |
| `leaf-su00-r1` | 192.168.122.6 | `swp1`, `swp2` |
| `leaf-su00-r2` | 192.168.122.7 | `swp1`, `swp2` |
| `leaf-su00-r3` | 192.168.122.11 | `swp1`, `swp2` |

`hgxfab` is node type `hgx_32` → 8 GPU rails per server, 2 cables to each of the 4 leaves.

| Thing | Value |
|---|---|
| ONES API | `https://10.4.5.129:8443` |
| RADIUS server | `192.168.122.1` (container `dot1x-radius`, host networking) |
| RADIUS shared secret | `testing123` |
| Supplicant identity | `fabric_user` / `fabric_pass` |

### 1.3 Token

Auth is a self-signed HS256 JWT. Mint it with **every** permission — the dot1x endpoints need
`fabric.read` / `fabric.deploy`, but tenant create and allocate need `fabric.tenancy`.

```bash
SECRET=$(docker exec ones-fm cat /app/certs/shared-common.json \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['jwtEncoder'])")

python3 - "$SECRET" > ~/dot1x-lab/token.txt <<'EOF'
import sys, hmac, hashlib, base64, json, time
secret = sys.argv[1].encode()
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b'=')
hdr = b64(json.dumps({"alg":"HS256","typ":"JWT"},separators=(',',':')).encode())
now = int(time.time())
perms = ["fabric.read","fabric.deploy","fabric.tenancy",
         "device.read","device.manage","device.configure","device.reboot","device.upgrade",
         "device.backup","device.restore","device.rma.execute","device.bootstrap.manage",
         "file.read","file.manage"]
pl = b64(json.dumps({"username":"claude","name":"claude","role":"admin","title":"admin",
    "firstname":"c","lastname":"c","permissions":perms,
    "iat":now,"exp":now+86400},separators=(',',':')).encode())
msg = hdr + b'.' + pl
print((msg + b'.' + b64(hmac.new(secret,msg,hashlib.sha256).digest())).decode())
EOF

chmod 600 ~/dot1x-lab/token.txt
export TOKEN=$(cat ~/dot1x-lab/token.txt)
```

The token lasts 24 h. **Mint it on the morning of the demo**, not the night before.

### 1.4 Command conventions

| Form | Shows |
|---|---|
| `... \| jq` | the response body, formatted |
| `... -D /dev/stderr \| jq` | the body **plus** the status line and `ETag` header |
| `... -o /dev/null -w '%{http_code}\n'` | only the status code |

`-k` is required on every call — ONES serves a self-signed certificate.
Port is **8443**. `8089` appears in `docker ps` but is not published to the host.

---

## 2. Pre-flight

Run 30 minutes before the demo. Each of these has cost real time when skipped.

```bash
export TOKEN=$(cat ~/dot1x-lab/token.txt)

# 1. no 802.1X configuration on the fabric
curl -sk -o /dev/null -w 'config:  %{http_code}\n' \
  https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config -H "Authorization: Bearer $TOKEN"

# 2. no tenants
curl -sk -o /dev/null -w 'tenants: %{http_code}\n' \
  https://10.4.5.129:8443/fabrics/hgxfab/tenants -H "Authorization: Bearer $TOKEN"

# 3. every leaf's NVUE API answers
for ip in 192.168.122.5 192.168.122.6 192.168.122.7 192.168.122.11; do
  printf "%-16s nvue: " $ip
  curl -sk -o /dev/null -w "%{http_code}\n" --connect-timeout 5 https://$ip:8765/nvue_v1/
done

# 4. RADIUS container is running
docker ps --format '{{.Names}}\t{{.Status}}' | grep dot1x-radius
```

Captured 2026-12-10:

```
config:  404
tenants: 204
192.168.122.5    nvue: 401
192.168.122.6    nvue: 401
192.168.122.7    nvue: 401
192.168.122.11   nvue: 401
dot1x-radius	Up 22 hours
```

`404` and `204` mean *clean*. `401` from NVUE means *alive* — it is answering and demanding auth.

On the **leaf** terminal:

```
cumulus@leaf-su00-r0:~$ nv config show -o commands | grep -c dot1x
0
```

On the **host** terminal — 8 supplicants, one per rail:

```
ubuntu@hgx-su00-h00:~$ pgrep -c wpa_supplicant
8
```

**If that is not 8** — or the host is new — run the setup script on it; it is idempotent, so
running it on a host that is already correct changes nothing:

```bash
scp tools/dot1x-supplicant/setup-supplicant.sh ubuntu@192.168.122.8:/tmp/
ssh -t ubuntu@192.168.122.8 'sudo /tmp/setup-supplicant.sh'   # --verify looks, changes nothing
```

`ssh -t` matters: without a tty `sudo` cannot prompt, and over SSH it fails *silently*.

It installs `wpasupplicant`, writes `/etc/wpa_supplicant/wired.conf` with the identity from §1.2,
and enables one `dot1x@<rail>` unit per rail. Options, the three-host loop and what it leaves on
the host: [tools/dot1x-supplicant/README.md](../../tools/dot1x-supplicant/README.md). The hand-run
of the same procedure, with every output, is in
[supplicant-setup-transcript.md](supplicant-setup-transcript.md).

**If check 3 returns `000`** on a leaf, nvued's four generated nginx files have been truncated to
zero bytes — `nginx`, `nvued` and `nginx -t` all still report healthy. Repair procedure:
[tools/dot1x-radius/testing/README.md](../../tools/dot1x-radius/testing/README.md) § *Repairing NVUE*.
Do it before the demo; there is no fast fix live.

**Also do §5.2 before the demo** — it strips any RADIUS wiring left over from a previous fabric.
The rules themselves are generated live at §5.3; nothing is pre-built. If the lab was rebuilt since
the last run, the longer §5.8 walks the same cleanup with a check after every step.

---

## 3. Endpoint reference

| # | Method and path | Permission | Step |
|---|---|---|---|
| 1 | `GET /fabrics/hgxfab/dot1x/config` | `fabric.read` | 4.1, 4.4 |
| 2 | `PUT /fabrics/hgxfab/dot1x/config` | `fabric.deploy` | 4.2, 4.3 |
| 3 | `PATCH /fabrics/hgxfab/dot1x/config` | `fabric.deploy` | 4.13 |
| 4 | `DELETE /fabrics/hgxfab/dot1x/config` | `fabric.deploy` | 4.15 |
| 5 | `POST /fabrics/hgxfab/dot1x/config/sync` | `fabric.deploy` | 4.14 |
| 6 | `GET /fabrics/hgxfab/dot1x/config/drift` | `fabric.read` | 4.5 |
| 7 | `POST /fabrics/hgxfab/tenants` | `fabric.tenancy` | 4.6 |
| 8 | `PATCH /fabrics/hgxfab/tenants/red/allocation-mode` | `fabric.deploy` | 4.7 |
| 9 | `GET /fabrics/hgxfab/dot1x/sessions` | `fabric.read` | 4.11 |
| 10 | `GET /fabrics/hgxfab/tenants/red/dot1x/sessions` | `fabric.read` | 4.11 |
| 11 | `POST /fabrics/hgxfab/tenants/red/dot1x/reauthenticate` | `fabric.deploy` | 4.12 |
| 12 | `GET /fabrics/hgxfab/dot1x/radius-export` | `fabric.read` | 4.9 |

Allocation and release use the existing tenant API, which is not a dot1x endpoint:

| | Method and path | Permission | Step |
|---|---|---|---|
| — | `PATCH /fabrics/hgxfab/tenants/red` | `fabric.tenancy` | 4.8, 4.14 |
| — | `DELETE /fabrics/hgxfab/tenants/red` | `fabric.tenancy` | 4.15 |

### Headers and parameters used by the write endpoints (2, 3, 4, 5)

| Header / parameter | Meaning |
|---|---|
| `If-Match: "<version>"` | required on any write to a configuration that already exists |
| `Idempotency-Key: <key>` | a retried request returns the original job instead of starting a new one |
| `?dry_run=true` | validate and return the plan; store nothing, contact no switch |
| `?acknowledgeDisruption=true` | required when a disruptive field changes and a dynamic tenant exists |
| `Prefer: respond-async` | return `202` with an `operationId` instead of waiting |

---

## 4. Demo sequence

### 4.1 Confirm the fabric has no 802.1X · endpoint 1

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config \
  -H "Authorization: Bearer $TOKEN" | jq
```

```json
{
  "status": "error",
  "message": "Fabric 'hgxfab' has no 802.1X configuration.",
  "error": { "code": "DOT1X_NOT_CONFIGURED",
             "detail": "Fabric 'hgxfab' has no 802.1X configuration." }
}
```

**Leaf** — nothing configured:

```
cumulus@leaf-su00-r0:~$ nv config show -o commands | grep -c dot1x
0

cumulus@leaf-su00-r0:~$ nv config show -o commands | grep 'swp1 '
nv set interface swp1 ipv4 address 172.16.0.1/31
```

An ordinary routed port. No `dot1x`, no `vrf`.

**Host** — the baseline data plane. The port is open, with no authentication:

```
ubuntu@hgx-su00-h00:~$ ping -c3 -W2 -I ens4 172.16.0.1
3 packets transmitted, 3 received, 0% packet loss, time 2003ms
```

> Keep this ping. It is run again at 4.10 and 4.14 and the answer changes each time.
> It is the only check that proves 802.1X is actually gating traffic — everything else reads config.

Take a snapshot on the leaf so the change can be diffed later:

```
cumulus@leaf-su00-r0:~$ nv config show -o commands > /tmp/baseline.txt
```

---

### 4.2 Dry run the configuration · endpoint 2

Nothing is stored and no switch is contacted.

```bash
curl -sk -X PUT 'https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config?dry_run=true' \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"scope":"perTenant","radiusServer":{"address":"192.168.122.1","sharedSecret":"testing123"}}' \
  | jq
```

Two things to point out in the response:

- `"shared-secret": "***"` — the secret is masked even in the plan
- the plan contains **`PATCH /system/dot1x` only**, with no `/interface` operations

---

### 4.3 Apply the configuration · endpoint 2

```bash
time curl -sk -D /dev/stderr -X PUT https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"scope":"perTenant","radiusServer":{"address":"192.168.122.1","sharedSecret":"testing123"}}' \
  | jq '.data.config.status, [.data.job.leaves[] | {hostname, state, nvueRevision}]'
```

```
HTTP/1.1 201
ETag: "1"
real    0m17.1s
```
```json
{ "state": "applied", "leavesTotal": 4, "leavesApplied": 4,
  "lastJobId": "DOT1X_hgxfab_...", "lastAppliedAt": "2026-12-10T..." }
[ { "hostname": "leaf-su00-r0", "state": "applied", "nvueRevision": "47" },
  { "hostname": "leaf-su00-r1", "state": "applied", "nvueRevision": "46" },
  { "hostname": "leaf-su00-r2", "state": "applied", "nvueRevision": "46" },
  { "hostname": "leaf-su00-r3", "state": "applied", "nvueRevision": "51" } ]
```

**`201` means created.** A later `PUT` replacing an existing configuration returns `200`.

#### Leaf check — what landed

```
cumulus@leaf-su00-r0:~$ nv config show -o commands | grep dot1x
nv set system dot1x dynamic-vrf required
nv set system dot1x pre-auth allow-protocol lldp both
nv set system dot1x radius nas-identifier leaf-su00-r0
nv set system dot1x radius nas-ip-address 192.168.122.5
nv set system dot1x radius server 192.168.122.1 accounting-port 1813
nv set system dot1x radius server 192.168.122.1 authentication-port 1812
nv set system dot1x radius server 192.168.122.1 priority 1
nv set system dot1x radius server 192.168.122.1 shared-secret '*'
nv set system dot1x radius server 192.168.122.1 vrf mgmt
nv set system dot1x reauth-timeout-ignore yes
nv set system dot1x reauthentication-interval 60
nv set system dot1x tx-identity-request interval 1
nv set system dot1x tx-identity-request state enabled
```

**13 lines, all `system`. No `interface` lines.** Under `perTenant` scope the leaf now knows *how*
to authenticate, but no port is demanding it yet. Confirm:

```
cumulus@leaf-su00-r0:~$ nv config show -o commands | grep 'swp1 '
nv set interface swp1 ipv4 address 172.16.0.1/31
```

| Line | Purpose |
|---|---|
| `dynamic-vrf required` | the leaf **rejects** a RADIUS accept that carries no VRF, instead of falling back to the default VRF |
| `radius nas-identifier` | identifies the leaf to RADIUS; with `NAS-Port-Id` it names exactly one cable |
| `radius nas-ip-address` | source address the leaf uses for RADIUS packets |
| `authentication-port 1812` | destination port for Access-Request / Access-Accept — carries `Nvidia-VRF-Name` |
| `accounting-port 1813` | destination port for Accounting-On/Start/Stop — audit only |
| `radius ... vrf mgmt` | RADIUS traffic is sourced from the management VRF, so it is independent of tenant VRFs |
| `shared-secret '*'` | the switch never reveals it; ONES returns only `sharedSecretSet: true` |
| `pre-auth allow-protocol lldp both` | LLDP passes on a blocked port, so cable verification still works before authentication |
| `reauthentication-interval 60` | each host re-authenticates every 60 s |
| `reauth-timeout-ignore yes` | if RADIUS stops answering, bound hosts stay bound instead of being evicted |
| `tx-identity-request state enabled` | the leaf prompts the host rather than waiting for it to start |

---

### 4.4 Read back the configuration · endpoint 1

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config \
  -H "Authorization: Bearer $TOKEN" | jq
```

```json
{
  "status": "success",
  "data": {
    "radiusServer": {
      "address": "192.168.122.1",
      "sharedSecretSet": true,
      "authPort": 1812,
      "acctPort": 1813,
      "vrf": "mgmt"
    },
    "reauthenticationInterval": 60,
    "reauthTimeoutIgnore": true,
    "txIdentityRequest": { "enabled": true, "delay": 1, "interval": 1 },
    "preAuthLldp": "both",
    "version": 1,
    "status": { "state": "applied", "leavesTotal": 4, "leavesApplied": 4 },
    "tenantCount": 0,
    "dynamicTenantCount": 0
  }
}
```

Two things to say out loud:

- `sharedSecretSet: true` — the secret is stored but **never returned**.
- There is no scope or fabric default in the answer: a tenant is static unless it asks to be
  dynamic. The feature is opt-in per tenant.

---

### 4.5 Check for drift · endpoint 6

Reads all four leaves live and compares them with the stored configuration.

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config/drift \
  -H "Authorization: Bearer $TOKEN" | jq '.data.leaves'
```

```json
[ { "hostname": "leaf-su00-r0", "state": "in_sync", "differences": [] },
  { "hostname": "leaf-su00-r1", "state": "in_sync", "differences": [] },
  { "hostname": "leaf-su00-r2", "state": "in_sync", "differences": [] },
  { "hostname": "leaf-su00-r3", "state": "in_sync", "differences": [] } ]
```

Optional party trick — change the leaf by hand and show it detected:

```
cumulus@leaf-su00-r0:~$ nv set system dot1x reauthentication-interval 90
cumulus@leaf-su00-r0:~$ nv config apply -y
```

Re-run the drift call: `leaf-su00-r0` becomes `drifted`. Fix it with endpoint 5 (see 4.14).

---

### 4.6 Create a dynamic tenant · endpoint 7

```bash
curl -sk -X POST https://10.4.5.129:8443/fabrics/hgxfab/tenants \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"tenantName":"red","maxGpusAllowed":8,"allocationMode":"dynamic"}' | jq
```

```
HTTP 201     "allocationMode":"dynamic"   "vrfName":"Vrfred"   "vniId":4001
```

Constraints:

- `tenantName` matches `^[A-Za-z][A-Za-z0-9_-]{0,11}$` — max 12 characters, starts with a letter
- `maxGpusAllowed` ≤ distinct servers × GPUs per node type. `hgxfab` is `hgx_32` = **8 per server**,
  so one server → `8`. Over that: `400 MAX_GPUS_INVALID`
- `allocationMode` is `static` (default) or `dynamic`

**Static vs dynamic** — the heart of the feature:

| | static tenant | dynamic tenant |
|---|---|---|
| ONES writes onto the port | `vrf Vrf<name>` | `dot1x` settings, **no VRF** |
| VRF decided by | ONES, at allocation | RADIUS, per session |
| Port before authentication | already in the tenant VRF | locked, nothing passes |

**Leaf** — creating a tenant changes no switch:

```
cumulus@leaf-su00-r0:~$ nv config show -o commands | grep -c dot1x
13
```

Still 13. Still no interface lines.

---

### 4.7 Allocation-mode guard · endpoint 8

Run it **now** (succeeds — the tenant holds no servers), then again **after** 4.8 to show the guard.

```bash
curl -sk -X PATCH https://10.4.5.129:8443/fabrics/hgxfab/tenants/red/allocation-mode \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"allocationMode":"static"}' | jq
```

Set it back before continuing:

```bash
curl -sk -X PATCH https://10.4.5.129:8443/fabrics/hgxfab/tenants/red/allocation-mode \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"allocationMode":"dynamic"}' | jq
```

After 4.8 the same call returns:

```json
{ "status": "error",
  "message": "Cannot change the allocation mode of tenant 'red': 1 server(s) are allocated to it, and their leaf ports are configured for the current mode. Detach them first.",
  "error": { "code": "TENANT_HAS_ALLOCATED_SERVERS" } }
```
```
HTTP 409
```

The mode decides what is written onto the ports, so it cannot change while ports are written.

---

### 4.8 Allocate the server

```bash
time curl -sk -X PATCH https://10.4.5.129:8443/fabrics/hgxfab/tenants/red \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"operation":"ADD","servers":[{"serverName":"hgx-su00-h00","shared":false}]}' | jq
```

```json
{ "status": "success", "message": "GPU update processed successfully." }
```
```
real    0m59.8s
```

`operation` is `ADD` or `DELETE` — not `REMOVE`. Takes about a minute; a full NVUE revision is
pushed to each leaf.

#### Leaf check — the diff

```
cumulus@leaf-su00-r0:~$ nv config show -o commands > /tmp/allocated.txt
cumulus@leaf-su00-r0:~$ diff /tmp/baseline.txt /tmp/allocated.txt
> nv set interface swp1 dot1x eap enabled
> nv set interface swp1 dot1x host-mode multi-host
> nv set interface swp1 dot1x mba disabled
> nv set interface swp2 dot1x eap enabled
> nv set interface swp2 dot1x host-mode multi-host
> nv set interface swp2 dot1x mba disabled
> nv set vrf Vrfred evpn state enabled
> nv set vrf Vrfred evpn vni 4001
> nv set vrf Vrfred router bgp address-family ipv4-unicast state enabled
> nv set vrf Vrfred router bgp address-family l2vpn-evpn state enabled
> ...
```

`swp1` and `swp2` both change — `hgx-su00-h00` has two cables into this leaf. The same thing
happened on the other three leaves.

Three points to make:

1. **`eap enabled` locks the port.** `swp1` is now unauthorized — only EAPOL and LLDP pass.
2. **There is no `vrf` line on `swp1`.** This is deliberate and is the core of the design. A VRF
   written onto the port would become the *pre-authentication* VRF, making the tenant's network
   reachable before anyone authenticates. The VRF arrives from RADIUS, per session.
3. **`Vrfred` exists on the leaf but is attached to no port.** The tenant network is built and
   waiting for someone to authenticate into it.

Show point 3 directly:

```
cumulus@leaf-su00-r0:~$ nv config show -o commands | grep -c 'interface swp.* vrf Vrfred'
0
```

---

### 4.9 Read the RADIUS export · endpoint 12

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/dot1x/radius-export \
  -H "Authorization: Bearer $TOKEN" | jq
```

```json
{
  "status": "success",
  "data": {
    "vendor": { "name": "Nvidia", "id": 5703, "attribute": "Nvidia-VRF-Name",
                "attributeId": 2, "type": "string" },
    "clients": [
      { "hostname": "leaf-su00-r0", "nasIpAddress": "192.168.122.5",  "nasIdentifier": "leaf-su00-r0" },
      { "hostname": "leaf-su00-r1", "nasIpAddress": "192.168.122.6",  "nasIdentifier": "leaf-su00-r1" },
      { "hostname": "leaf-su00-r2", "nasIpAddress": "192.168.122.7",  "nasIdentifier": "leaf-su00-r2" },
      { "hostname": "leaf-su00-r3", "nasIpAddress": "192.168.122.11", "nasIdentifier": "leaf-su00-r3" }
    ],
    "portMappings": [
      { "nasIdentifier": "leaf-su00-r0", "nasPortId": "swp1", "vrfName": "Vrfred",
        "tenantName": "red", "serverName": "hgx-su00-h00" },
      { "nasIdentifier": "leaf-su00-r0", "nasPortId": "swp2", "vrfName": "Vrfred",
        "tenantName": "red", "serverName": "hgx-su00-h00" },
      "... 6 more, two per leaf ..."
    ]
  }
}
```

Just the pair you are watching:

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/dot1x/radius-export \
  -H "Authorization: Bearer $TOKEN" \
  | jq '.data.portMappings[] | select(.nasIdentifier=="leaf-su00-r0" and .nasPortId=="swp1")'
```

The body contains **no shared secret and no password** — it is safe to log or pass through a
pipeline. One `hgx_32` server across four leaves produces **8** port mappings.

§5.3 turns this into RADIUS policy.

---

### 4.10 Confirm the port is closed

**Host** — same ping as 4.1, opposite result:

```
ubuntu@hgx-su00-h00:~$ ping -c3 -W2 -I ens4 172.16.0.1
3 packets transmitted, 0 received, 100% packet loss, time 2029ms
```

**Leaf** — the port says why:

```
cumulus@leaf-su00-r0:~$ nv show interface swp1 dot1x
...  NOT AUTHORIZED  fabric_user  ...
```

The port is locked and RADIUS has no rule for it yet. The supplicant is trying every second and
being rejected. **Run §5.3 now.**

---

### 4.11 Sessions · endpoints 9 and 10

After §5.3, the supplicant binds on its own within the 60 s re-authentication interval.

**Leaf** — what the hardware reports:

```
cumulus@leaf-su00-r0:~$ nv show interface swp1 dot1x
0c:5d:74:6a:00:01   MD5   DC4C48206F94269D   AUTHORIZED   fabric_user   Vrfred
```

That `Vrfred` at the end came from RADIUS, not from ONES.

**Endpoint 9** — the whole fabric:

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/dot1x/sessions \
  -H "Authorization: Bearer $TOKEN" | jq
```

```json
{ "status": "success",
  "data": {
    "sessions": [
      { "hostname": "leaf-su00-r0", "interface": "swp1", "serverName": "hgx-su00-h00",
        "tenantName": "red", "expectedVrf": "Vrfred", "state": "bound", "actualVrf": "Vrfred",
        "username": "fabric_user", "macAddress": "0c:5d:74:6a:00:01", "authType": "MD5",
        "sessionId": "DC4C48206F94269D" }
    ],
    "total": 8, "unreachableLeaves": [] } }
```

A one-line summary that reads well on a projector:

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/dot1x/sessions \
  -H "Authorization: Bearer $TOKEN" \
  | jq -r '.data.sessions[] | "\(.hostname)  \(.interface)  \(.state)  \(.actualVrf)"'
```

```
leaf-su00-r0  swp1  bound  Vrfred
leaf-su00-r0  swp2  bound  Vrfred
leaf-su00-r1  swp1  bound  Vrfred
...
```

**Endpoint 10** — one tenant only:

```bash
curl -sk https://10.4.5.129:8443/fabrics/hgxfab/tenants/red/dot1x/sessions \
  -H "Authorization: Bearer $TOKEN" | jq
```

Useful query parameters on endpoint 9:

```bash
curl -sk 'https://10.4.5.129:8443/fabrics/hgxfab/dot1x/sessions?hostname=leaf-su00-r0' -H "Authorization: Bearer $TOKEN" | jq
curl -sk 'https://10.4.5.129:8443/fabrics/hgxfab/dot1x/sessions?state=bound'            -H "Authorization: Bearer $TOKEN" | jq
curl -sk 'https://10.4.5.129:8443/fabrics/hgxfab/dot1x/sessions?serverName=hgx-su00-h00' -H "Authorization: Bearer $TOKEN" | jq
curl -sk 'https://10.4.5.129:8443/fabrics/hgxfab/dot1x/sessions?limit=50'               -H "Authorization: Bearer $TOKEN" | jq
```

Nothing is stored or cached — each call reads every east-west leaf once. There is no poller.

**`expectedVrf` vs `actualVrf`** is the column that matters: ONES knows which VRF the port *should*
be in and reads which one it *is* in. A disagreement is reported as `vrf_mismatch` and logged as a
warning; ONES does not silently rewrite the switch.

| `state` | Allocated | The leaf reports |
|---|---|---|
| `bound` | yes | authorized, in the tenant's VRF |
| `bound_radius_unreachable` | yes | authorized, kept because RADIUS does not answer |
| `awaiting_authentication` | yes | no session |
| `rejected` | yes | a session that is not authorized |
| `vrf_mismatch` | yes | authorized, in another VRF |
| `unallocated_bound` | no | authorized into some VRF — a released port whose RADIUS rule is not yet withdrawn |
| `unallocated` | no | no session; listed only with `includeUnallocated=true` |
| `unknown` | either | the leaf did not answer; also in `unreachableLeaves` |

#### Data plane — the payoff

```
ubuntu@hgx-su00-h00:~$ ping -c3 -W2 -I ens4 172.16.0.1
3 packets transmitted, 3 received, 0% packet loss, time 2003ms
```

Open at 4.1, closed at 4.10, open again now — this time because **RADIUS authorised it into a VRF
RADIUS chose**. Same command, three different reasons.

> The ping proves the port forwards. It does **not** prove which VRF — the leaf's `172.16.0.1`
> moves into `Vrfred` along with the port, and the host cannot tell. For the VRF, use the sessions
> endpoint or `nv show interface swp1 dot1x`.

> `ping` always prints the words "packet loss" — it is the name of the statistic. Read the number
> in front of it.

---

### 4.12 Force re-authentication · endpoint 11

```bash
curl -sk -X POST https://10.4.5.129:8443/fabrics/hgxfab/tenants/red/dot1x/reauthenticate \
  -H "Authorization: Bearer $TOKEN" | jq
```

```json
{ "status": "success",
  "message": "8 session(s) de-authenticated; the hosts log in again.",
  "data": { "tenantName": "red", "deauthenticated": 8, "skipped": 0, "failed": 0,
            "ports": [ { "hostname": "leaf-su00-r0", "interface": "swp1",
                         "macAddress": "0c:5d:74:6a:00:01", "result": "deauthenticated" } ] } }
```

Limit it to the one port you are watching:

```bash
curl -sk -X POST https://10.4.5.129:8443/fabrics/hgxfab/tenants/red/dot1x/reauthenticate \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"ports":[{"hostname":"leaf-su00-r0","interface":"swp1"}]}' | jq
```

Re-run endpoint 9: every session ID has changed and all are back to `bound`. A second tenant's
session IDs are untouched — the action is scoped to one tenant.

Use it after changing a RADIUS rule, instead of waiting out the 60 s interval.

---

### 4.13 Disruption guard and `If-Match` · endpoint 3

```bash
curl -sk -X PATCH https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'If-Match: "1"' \
  -d '{"reauthenticationInterval":120}' | jq
```

```json
{ "status": "error",
  "message": "... Repeat the request with acknowledgeDisruption=true to proceed; leaves change one at a time.",
  "error": { "code": "DISRUPTION_NOT_ACKNOWLEDGED" } }
```
```
HTTP 409
```

Proceed deliberately:

```bash
curl -sk -D /dev/stderr -X PATCH \
  'https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config?acknowledgeDisruption=true' \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'If-Match: "1"' \
  -d '{"reauthenticationInterval":120}' | jq
```

```
HTTP/1.1 200
ETag: "2"
```

Disruptive fields are `radiusServer`, `reauthenticationInterval`, `reauthTimeoutIgnore` and
`txIdentityRequest` — changing any of them makes every host on a leaf re-authenticate.
`preAuthLldp` is not disruptive. A disruptive job changes **one leaf at a time**, so a host
loses one rail at a time rather than all eight.

#### The ETag

The ETag is the configuration's `version`, and it increments **only when the desired state actually
changes** — a `PUT` that rewrites the same values leaves it alone.

```bash
# missing If-Match on an existing configuration
curl -sk -o /dev/null -w '%{http_code}\n' -X PUT \
  https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"scope":"perTenant","radiusServer":{"address":"192.168.122.1","sharedSecret":"testing123"}}'
```
```
428          PRECONDITION_REQUIRED — you forgot the header
```

```bash
# stale version
curl -sk -o /dev/null -w '%{http_code}\n' -X PUT \
  https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -H 'If-Match: "1"' \
  -d '{"scope":"perTenant","radiusServer":{"address":"192.168.122.1","sharedSecret":"testing123"}}'
```
```
412          PRECONDITION_FAILED — someone else changed it; re-read and retry
```

Restore the interval before moving on (note `If-Match: "2"`):

```bash
curl -sk -X PATCH \
  'https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config?acknowledgeDisruption=true' \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'If-Match: "2"' \
  -d '{"reauthenticationInterval":60}' | jq
```

---

### 4.14 Release the server

```
cumulus@leaf-su00-r0:~$ nv config show -o commands > /tmp/before-release.txt
```

```bash
time curl -sk -X PATCH https://10.4.5.129:8443/fabrics/hgxfab/tenants/red \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"operation":"DELETE","servers":[{"serverName":"hgx-su00-h00","shared":false}]}' | jq
```

```json
{ "status": "success", "message": "GPU update processed successfully." }
```
```
real    0m25.8s
```

```
cumulus@leaf-su00-r0:~$ nv config show -o commands > /tmp/released.txt
cumulus@leaf-su00-r0:~$ diff /tmp/before-release.txt /tmp/released.txt
< nv set interface swp1 dot1x eap enabled
< nv set interface swp1 dot1x host-mode multi-host
< nv set interface swp1 dot1x mba disabled
< nv set interface swp2 dot1x eap enabled
< ...
< nv set vrf Vrfred evpn vni 4001
< ...
```

Everything added at 4.8 is gone. Better still:

```
cumulus@leaf-su00-r0:~$ diff /tmp/baseline.txt /tmp/released.txt
```

The only remaining difference is the 13 `system dot1x` lines from 4.3 — the port itself is back
exactly as it started.

**802.1X is removed from the port.** Under `perTenant` scope a released port goes back to being an
ordinary open routed port in the default VRF:

```
ubuntu@hgx-su00-h00:~$ ping -c3 -W2 -I ens4 172.16.0.1
3 packets transmitted, 3 received, 0% packet loss, time 2003ms
```

When the **last** port of a tenant on a leaf is released, ONES removes the tenant VRF first, then
de-authenticates the session — the other order leaves the host briefly bound to a VRF being deleted.

#### The withdrawn `fabricWide` scope

This runbook describes the only behaviour the API now offers. A second scope, `fabricWide`,
existed in earlier builds and was withdrawn: `scope` can no longer be sent or read. It differed
as follows, and a fabric configured that way before the change still behaves like this.

| | per-tenant (this runbook) | stored as `fabricWide` |
|---|---|---|
| 802.1X appears when | the port is **allocated** | the configuration is **applied**, tenants or not |
| A released port | loses `dot1x`, is **open** | **keeps** `dot1x`, is **closed** |
| Released host's data plane | 0 % loss | 100 % loss on all rails |
| Static tenants | allowed, side by side with dynamic | refused — `ALLOCATION_MODE_NOT_ALLOWED` |

Measured in [api-test-phase8.md](api-test-phase8.md).

#### Push the stored configuration again · endpoint 5

Use after a leaf has been repaired, replaced, or edited by hand — including the drift you created
at 4.5.

```bash
curl -sk -X POST https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config/sync \
  -H "Authorization: Bearer $TOKEN" | jq
```

Re-run endpoint 6 afterwards; every leaf should return to `in_sync`.

---

### 4.15 Tear down · endpoint 4

The API enforces the order.

```bash
# 1. release the server  (skip if 4.14 already did this)
curl -sk -X PATCH https://10.4.5.129:8443/fabrics/hgxfab/tenants/red \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"operation":"DELETE","servers":[{"serverName":"hgx-su00-h00","shared":false}]}' | jq

# 2. delete the tenant        — while it still holds servers: 409 GPUS_ALLOCATED
curl -sk -X DELETE https://10.4.5.129:8443/fabrics/hgxfab/tenants/red \
  -H "Authorization: Bearer $TOKEN" | jq

# 3. remove the configuration — while any dynamic tenant exists: 409 DYNAMIC_TENANTS_EXIST
curl -sk -X DELETE https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config \
  -H "Authorization: Bearer $TOKEN" -H 'If-Match: "1"' | jq
```

```json
{ "status": "success", "message": "802.1X configuration removed." }
```

Use whatever `version` endpoint 1 last reported in the `If-Match` — `"2"` if you ran 4.13.

Verify nothing was left behind:

```
cumulus@leaf-su00-r0:~$ nv config show -o commands > /tmp/final.txt
cumulus@leaf-su00-r0:~$ diff /tmp/baseline.txt /tmp/final.txt && echo "identical to baseline"
identical to baseline
```

```bash
curl -sk -o /dev/null -w 'config:  %{http_code}\n' \
  https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config -H "Authorization: Bearer $TOKEN"
curl -sk -o /dev/null -w 'tenants: %{http_code}\n' \
  https://10.4.5.129:8443/fabrics/hgxfab/tenants -H "Authorization: Bearer $TOKEN"
```
```
config:  404
tenants: 204
```

Back to the pre-flight state.

---

## 5. RADIUS server configuration

§5.2 is pre-demo cleanup. §5.3 runs **live**, between 4.10 and 4.11 — it is the step that turns a
locked port into a usable one, and it is worth doing in front of the audience.

### 5.1 Why this is a separate step

ONES configures switches. It does **not** configure the RADIUS server — that is identity
infrastructure, and it might be FreeRADIUS, Cisco ISE, Microsoft NPS or Aruba ClearPass. ONES has
no write credentials into it and could not speak all their dialects.

The boundary is:

> **ONES publishes facts (endpoint 12). You translate them into your RADIUS's configuration.**

`tools/dot1x-radius/ones_radius_sync.py` is a **reference implementation** of that translation for
FreeRADIUS 3. Replace it with whatever your RADIUS needs.

### 5.2 Pre-demo — leave FreeRADIUS clean

Nothing is generated here. The rules are produced **live** in §5.3, in front of the audience,
because watching an allocation turn into a RADIUS rule is the point of the demo.

All this step does is make sure the server is not still wired to a **previous** fabric. It reaches
the ONES-generated files through `$INCLUDE` lines that carry the fabric name; if those still name
an old fabric, FreeRADIUS either refuses to start (file gone) or answers every request with
`Access-Reject` using leaf IPs that no longer exist — and the log says nothing, because RADIUS
silently drops packets from clients it does not recognise.

```bash
export FABRIC=hgxfab
export RADDB_DIR="$HOME/dot1x-lab/raddb"
export SYNC=~/ra2.3.1/SES_FM/tools/dot1x-radius/ones_radius_sync.py
```

These are the only values to change for a different fabric or RADIUS tree.

One command does the whole cleanup:

```bash
python3 $SYNC --clean --raddb-dir "$RADDB_DIR" --file-mode 0644 \
  --check-command "docker exec dot1x-radius /usr/sbin/freeradius -XC" \
  --restart-command "docker restart dot1x-radius"
```

```
INFO clients.conf: removed $INCLUDE ones-dot1x/clients-fab_8dec.conf
INFO authorize: removed $INCLUDE /etc/raddb/ones-dot1x/authorize-fab_8dec
INFO removed authorize-fab_8dec
INFO removed clients-fab_8dec.conf
INFO FreeRADIUS configuration check passed.
INFO FreeRADIUS restarted — it now trusts no leaf and holds no rule.
```

It removes every fabric's clients and authorize files **and their includes**, in that order — a
dangling `$INCLUDE` is fatal at startup and the container restarts on its own — then keeps the
**dictionary**, writing it if it is missing. The dictionary teaches FreeRADIUS the Nvidia vendor
attribute, is identical for every fabric, and the server cannot send `Nvidia-VRF-Name` without it.
`--dry-run` shows what it would remove without touching anything.

> The binary in `freeradius/freeradius-server:3.2.3` is **`/usr/sbin/freeradius`**.
> `docker exec dot1x-radius radiusd -XC` fails with *executable file not found*: `radiusd` is the
> Red Hat name, and the image only accepts it as the container command, where
> `/docker-entrypoint.sh` translates it. `docker exec` bypasses that entrypoint, so give the real
> path.

Confirm the state:

```bash
python3 $SYNC --status --raddb-dir "$RADDB_DIR"
```

```
generated files  /home/aviz/dot1x-lab/raddb/ones-dot1x
  dictionary.nvidia            present
  (no clients or authorize file — no port can authenticate)

includes         /home/aviz/dot1x-lab/raddb
  dictionary                   line 50   $INCLUDE ones-dot1x/dictionary.nvidia                ok
  clients.conf                 none
  authorize                    none

no problems found
```

**One include, one file.** That is the correct pre-demo state: the server is running, knows the
Nvidia attribute, and has no clients and no rules — so every port will be rejected until §5.3 runs.
Which is exactly what 4.10 demonstrates.

> **§5.8** is the same job written out by hand, with diagnosis and verification at each stage. Read
> it when the server is in a state you do not recognise, or when you want to know what `--clean`
> did; the command above is what to run.

#### Building the server from nothing

Only needed on a machine with no `dot1x-radius` container at all. `$RADDB_DIR` is a stock
FreeRADIUS 3 tree; the steps above then apply unchanged.

```bash
install -d -m 0755 "$RADDB_DIR/ones-dot1x"

docker run -d --name dot1x-radius --restart unless-stopped --network host \
  -v "$RADDB_DIR":/etc/raddb freeradius/freeradius-server:3.2.3 radiusd -f -l stdout
```

`--network host` is what puts the server on `192.168.122.1`, the address the leaves use. With
default bridge networking the leaves cannot reach it at all.

---

### 5.3 Generate the rules — live, between 4.10 and 4.11

This is the step the demo is built around. The port is locked (4.10); ONES has published the facts
(4.9); now turn those facts into RADIUS policy and watch the port open.

> **Generating the files does not authorize anything.** §5.2 deliberately left the two `$INCLUDE`
> lines out, so until they are added and the server is restarted, FreeRADIUS has never read
> `clients-$FABRIC.conf` or `authorize-$FABRIC` — the files exist and the server is blind to them.
> Every port stays `rejected`. That is why the command in step 1 does all of it in one go.

#### Step 0 — the two secret files, once

The script takes **no secret on the command line**, by design: a secret in `argv` lands in shell
history and in every `ps` listing on the box. It reads them from files, or from
`DOT1X_SHARED_SECRET` / `DOT1X_PASSWORD`. Without them it stops with:

```
ERROR No shared secret: give its file option or set DOT1X_SHARED_SECRET.
```

```bash
printf 'testing123'  > ~/dot1x-lab/radius-secret && chmod 600 ~/dot1x-lab/radius-secret
printf 'fabric_pass' > ~/dot1x-lab/supplicant-pw && chmod 600 ~/dot1x-lab/supplicant-pw
```

`printf` without `\n` matters. A trailing newline becomes part of the secret, and the only symptom
is every port staying `rejected` with nothing useful in the log.

Two values, two different jobs:

| File | Value | Where it is used |
|---|---|---|
| `radius-secret` | `testing123` | `clients-$FABRIC.conf` — authenticates the **leaf** to RADIUS |
| `supplicant-pw` | `fabric_pass` | `authorize-$FABRIC` — the credential the **host** proves |

#### Step 1 — one command: generate, wire, check, restart, prove

Check the variables first. Sourcing a stale `lab.env` is the usual way this goes wrong, and the
script will happily generate files for a fabric that no longer exists.

```bash
echo "FABRIC=[$FABRIC]  RADDB_DIR=[$RADDB_DIR]"
```

```bash
python3 $SYNC \
  --ones-url https://10.4.5.129:8443 \
  --fabric "$FABRIC" \
  --raddb-dir "$RADDB_DIR" \
  --identity fabric_user \
  --token-file "$HOME/dot1x-lab/token.txt" \
  --secret-file "$HOME/dot1x-lab/radius-secret" \
  --password-file "$HOME/dot1x-lab/supplicant-pw" \
  --file-mode 0644 --insecure \
  --check-command "docker exec dot1x-radius /usr/sbin/freeradius -XC" \
  --restart-command "docker restart dot1x-radius" \
  --verify --verify-prefix "docker exec -i dot1x-radius"
```

```
INFO Fabric hgxfab: 4 client(s), 8 port mapping(s), changed: clients-hgxfab.conf, authorize-hgxfab.
INFO wired clients.conf: $INCLUDE ones-dot1x/clients-hgxfab.conf
INFO wired authorize: $INCLUDE /etc/raddb/ones-dot1x/authorize-hgxfab
INFO FreeRADIUS configuration check passed.
INFO FreeRADIUS restarted.
INFO Verified: leaf-su00-r0 swp1 -> Access-Accept, Nvidia-VRF-Name = Vrfred.
```

Six things happened, and each one used to be a step of its own:

| | |
|---|---|
| the rules were generated from endpoint 12 | `clients-hgxfab.conf`, `authorize-hgxfab` |
| the two fabric includes were written | `--raddb-dir`, on the first run only |
| the files were given a mode the container can read | `--file-mode 0644` |
| FreeRADIUS was asked whether it would start | `--check-command` — on failure nothing is changed and nothing is restarted |
| the server was restarted, because something changed | `--restart-command` |
| the server was asked for the port you are watching | `--verify` — `Access-Accept` **and** the right VRF |

`--verify` is the line that matters before you start blaming the switch: `Access-Reject` here means
the rules are wrong and no amount of waiting will open the port. A wrong VRF means the server was
reloaded instead of restarted.

Show the audience what was generated — this is the translation ONES does **not** do for you:

```bash
cat "$RADDB_DIR/ones-dot1x/authorize-$FABRIC"
grep ipaddr "$RADDB_DIR/ones-dot1x/clients-$FABRIC.conf"
```
```
    ipaddr    = 192.168.122.5
    ipaddr    = 192.168.122.6
    ipaddr    = 192.168.122.7
    ipaddr    = 192.168.122.11
```

> Endpoint 12 returns `404 DOT1X_NOT_CONFIGURED` until 4.3 has run, and an **empty**
> `authorize-$FABRIC` until a server is allocated at 4.8. If the file comes out empty, you are
> ahead of the sequence.

Now go to 4.11. The supplicant binds on its own within the 60 s re-authentication interval, or
immediately if you run endpoint 11.

#### Re-running it later

The same command, unchanged. After the first run the includes are already in place, so it reports
only what moved:

```
INFO Fabric hgxfab: 4 client(s), 4 port mapping(s), changed: authorize-hgxfab.
INFO FreeRADIUS configuration check passed.
INFO FreeRADIUS restarted.
```

The script fetches endpoint 12, compares it with the export it stored last time, rewrites only what
changed, and restarts the server **only if something changed** — an allocation or a release is one
command either way. Add `--interval 30` and it becomes none at all: it runs as a daemon and
allocations propagate on their own.

The shared secret and supplicant password come from `--secret-file` / `--password-file` (step 0) or
from `DOT1X_SHARED_SECRET` / `DOT1X_PASSWORD`. They are never passed on the command line — nor is
the secret `radclient` uses for `--verify`, which is handed over in a file.

> `--restart-command` is split with `shlex`, not run through a shell — `"a && b"` will not work.
> Keep the `chmod` as a separate line, as above.


### 5.4 The three files

**`dictionary.nvidia`** — teaches FreeRADIUS the attribute. Static; written once.

```
VENDOR Nvidia 5703
BEGIN-VENDOR Nvidia
ATTRIBUTE Nvidia-VRF-Name 2 string
END-VENDOR Nvidia
```

RADIUS attributes are numbers on the wire. Without this, the server cannot name or send
*vendor 5703, attribute 2*.

**`clients-hgxfab.conf`** — which switches may talk to the server. RADIUS silently drops packets
from unknown addresses. Changes only when the fabric's leaves change.

```
client leaf-su00-r0 {
    ipaddr    = 192.168.122.5
    secret    = "testing123"
    shortname = leaf-su00-r0
}
```

**`authorize-hgxfab`** — the policy. One rule per allocated port. This is the only file that
churns: it is rewritten on every allocate and release.

```
# tenant red, server hgx-su00-h00
fabric_user NAS-Identifier == "leaf-su00-r0", NAS-Port-Id == "swp1", Cleartext-Password := "fabric_pass"
        Nvidia-VRF-Name := "Vrfred"
```

Read it as match conditions, then a reply:

| Part | Role |
|---|---|
| `fabric_user` | match this user name |
| `NAS-Identifier == "leaf-su00-r0"` | **and** the request came from this leaf |
| `NAS-Port-Id == "swp1"` | **and** it arrived on this port |
| `Cleartext-Password := "fabric_pass"` | the credential to check the supplicant against |
| `Nvidia-VRF-Name := "Vrfred"` | **reply:** place this session in `Vrfred` |

### 5.5 The idea the feature rests on

The match is on **which cable**, not **who**.

Every host in the fabric authenticates as the same identity, `fabric_user`. Tenancy is selected by
`NAS-Identifier` + `NAS-Port-Id`, which together name exactly one leaf port.

Two consequences:

- Moving a server between tenants is a RADIUS rule change. No host is touched and no credential is
  rotated.
- A port with **no rule** matches nothing, so RADIUS answers `Access-Reject` and the port stays
  locked. Default-deny comes for free.

Per-host credentials are compatible — the rules simply carry different identities. That is a
RADIUS-side decision, not an ONES one.

### 5.6 What happens on the wire

```
1.  host supplicant        --EAPOL-->          leaf-su00-r0 swp1

2.  leaf                   --Access-Request--> 192.168.122.1:1812
        User-Name       = "fabric_user"
        NAS-Identifier  = "leaf-su00-r0"
        NAS-Port-Id     = "swp1"
        NAS-IP-Address  = 192.168.122.5

3.  FreeRADIUS scans authorize-hgxfab; first matching rule wins

4.  leaf                   <--Access-Accept--  Nvidia-VRF-Name = "Vrfred"

5.  leaf: `dynamic-vrf required` is satisfied
         -> swp1 joins Vrfred, port state AUTHORIZED

6.  leaf                   --Accounting-Start--> 192.168.122.1:1813
```

Step 5 is where `dynamic-vrf required` from 4.3 matters: an Accept carrying **no** VRF is rejected
rather than silently leaving the host in the default VRF.

Verify the server answers correctly without involving a host — a good safety net to run at 5.3:

```bash
docker exec dot1x-radius bash -c \
  'printf "User-Name = \"fabric_user\"\nUser-Password = \"fabric_pass\"\nNAS-Identifier = \"leaf-su00-r0\"\nNAS-Port-Id = \"swp1\"\n" \
   | radclient -x 127.0.0.1:1812 auth testing123'
```

```
Received Access-Accept
    Nvidia-VRF-Name = "Vrfred"
```

If that says `Access-Reject`, the rules are wrong and no amount of waiting will fix the port.

Inspect the accounting stream (port 1813), which is audit only:

```bash
docker exec dot1x-radius sh -c \
  'grep -h "Acct-Status-Type" /var/log/freeradius/radacct/192.168.122.5/detail-* | sort | uniq -c'
```

```
     15  Acct-Status-Type = Accounting-On
     15  Acct-Status-Type = Start
     14  Acct-Status-Type = Stop
     14  Acct-Status-Type = Accounting-Off
```

### 5.7 Two rules that will bite

**Restart FreeRADIUS, never reload it.** `SIGHUP` re-reads the server configuration but **not** the
`files` module's rules. Measured on 3.2.3 after changing one port's VRF on disk:

| After | Answer |
|---|---|
| `SIGHUP` to the server | the **old** VRF |
| `SIGHUP` to PID 1 | the **old** VRF |
| **restart** | the new VRF |

After a release, a reloaded server keeps handing out the **previous tenant's** VRF.

**The generated files are mode `0640`.** If the FreeRADIUS user is not in the owning group the
server crash-loops; `docker ps` shows only `Restarting (1)` and the real error is in the log:

```
Error: /etc/freeradius/mods-config/files/authorize[1]: Could not open included file
       /etc/raddb/ones-dot1x/authorize-hgxfab: Permission denied
```

Give the directory and files to the FreeRADIUS group, or in this container lab pass
**`--file-mode 0644`** — which is why that option is on every sync command above, and why the
`chmod` that used to follow them is gone.

**`--check-command` turns this crash into a non-event.** It runs `freeradius -XC` after writing and
before restarting; if the server would not start, every file the run touched goes back to what it
was, byte for byte and mode for mode, and the restart does not happen:

```
ERROR Nothing was changed: every file is back as it was.
ERROR FreeRADIUS refused the configuration:
/etc/freeradius/mods-config/files/authorize[1]: Could not open included file
       /etc/raddb/ones-dot1x/authorize-hgxfab: Permission denied
```

The server is still up, still answering with the previous rules, and the exit status is 1.

---

### 5.8 Migrating a RADIUS server off a previous fabric — step by step

The situation this solves: **the fabric is new and clean, but FreeRADIUS is not.** The lab is
rebuilt often, and the RADIUS server is the one piece that survives a rebuild — so it is still
carrying the clients and rules of a fabric that no longer exists.

This was the real state of the lab on 2026-12-10, after `fab_8dec` was replaced by `hgxfab`.
Everything below is the actual procedure that was run.

> **Two commands now do all of it** — `--status` for steps 0–2, `--clean` for steps 3–5:
>
> ```bash
> python3 $SYNC --status --raddb-dir "$RADDB_DIR" --fabric "$FABRIC"
> python3 $SYNC --clean  --raddb-dir "$RADDB_DIR" --file-mode 0644 \
>   --check-command "docker exec dot1x-radius /usr/sbin/freeradius -XC" \
>   --restart-command "docker restart dot1x-radius"
> ```
>
> Read on for what they are doing and why each part matters — the hand procedure is still the
> better teacher, and the only thing to fall back on for a RADIUS server that is not FreeRADIUS.

#### Why it must be dealt with explicitly

ONES is not involved. Nothing in `GET /dot1x/config` or the drift endpoint will ever mention it,
because ONES configures switches and does not configure RADIUS (§5.1). The leaf will be configured
perfectly and still never authenticate.

Worse, the failure is **silent**. RADIUS drops packets from clients it does not recognise without
logging them, so the leaf sees no reply, the host never binds, and the RADIUS log is empty. There
is nothing to find unless you go and look at the server's own configuration.

| Symptom | Where you see it |
|---|---|
| Every session `rejected` or `awaiting_authentication` | endpoint 9 |
| `NOT AUTHORIZED` on every port | `nv show interface swp1 dot1x` |
| 100 % packet loss after §5.3 has supposedly run | the host's ping |
| Nothing at all in the RADIUS log | `docker logs dot1x-radius` |
| Container stuck in `Restarting (1)` | `docker ps` |

The last one happens when the stale files were deleted but the `$INCLUDE` lines were not: a missing
include is fatal at startup.

#### What survives a fabric change and what does not

| File | Fabric-specific? | Action |
|---|---|---|
| `ones-dot1x/dictionary.nvidia` | no — vendor 5703 is the same everywhere | **keep** |
| `ones-dot1x/clients-<fabric>.conf` | yes — leaf hostnames and mgmt IPs | delete, regenerate |
| `ones-dot1x/authorize-<fabric>` | yes — leaf, port, tenant VRF | delete, regenerate |
| the three `$INCLUDE` lines | two of them carry the fabric name | rewrite |

Nothing is salvageable except the dictionary. Do not try to hand-edit the old files into shape —
the sync script regenerates both from endpoint 12 in a second.

---

#### Step 0 — confirm the fabric really is clean

Do this first, so you are not chasing a RADIUS problem that is actually a fabric problem.

```bash
export TOKEN=$(cat ~/dot1x-lab/token.txt)
curl -sk -o /dev/null -w 'config:  %{http_code}\n' \
  https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config -H "Authorization: Bearer $TOKEN"
curl -sk -o /dev/null -w 'tenants: %{http_code}\n' \
  https://10.4.5.129:8443/fabrics/hgxfab/tenants -H "Authorization: Bearer $TOKEN"
```

```
config:  404
tenants: 204
```

`404` and `204` mean ONES holds nothing for this fabric. Any RADIUS content you find from here on
is stale by definition.

#### Step 1 — set the variables

```bash
export FABRIC=hgxfab
export RADDB_DIR="$HOME/dot1x-lab/raddb"
```

#### Step 2 — inventory what is actually there

Do not skip this: it is the only step that tells you *which* old fabric you are cleaning up, and
the names feed every later step.

```bash
python3 $SYNC --status --raddb-dir "$RADDB_DIR" --fabric "$FABRIC"
```

Captured before the migration:

```
generated files  /home/aviz/dot1x-lab/raddb/ones-dot1x
  dictionary.nvidia            present
  authorize-fab_8dec              28 B  0 rule(s)      mode 644
  clients-fab_8dec.conf          520 B  4 client(s)    mode 644

includes         /home/aviz/dot1x-lab/raddb
  dictionary                   line 50   $INCLUDE ones-dot1x/dictionary.nvidia                ok
  clients.conf                 line 289  $INCLUDE ones-dot1x/clients-fab_8dec.conf            ok
  authorize                    line 1    $INCLUDE /etc/raddb/ones-dot1x/authorize-fab_8dec     ok

problems
  ! fabric hgxfab is not wired in: clients-hgxfab.conf is not included
  ! fabric hgxfab is not wired in: authorize-hgxfab is not included
```

Two includes and two files naming `fab_8dec`, a fabric that no longer exists, and nothing for the
fabric you are about to demo. `--status` also names the two faults that are otherwise invisible: an
include whose file is gone (the server will not start) and an authorize include that is not on
line 1 (the stock `DEFAULT` above it matches first). It is the same command as step 7's
verification — run it before and after.

By hand, the same two facts:

```bash
grep -rn 'ones-dot1x' "$RADDB_DIR/dictionary" "$RADDB_DIR/clients.conf" \
  "$RADDB_DIR/mods-config/files/authorize"
grep ipaddr "$RADDB_DIR"/ones-dot1x/clients-*.conf
```

If those addresses are not the leaves in §1.2, **no leaf in the current fabric is a recognised
RADIUS client** and nothing will ever authenticate.

#### Step 3 — remove the includes *before* the files

Order matters. An `$INCLUDE` pointing at a deleted file stops FreeRADIUS from starting, so if the
container restarts for any reason in between — and it is running with `--restart unless-stopped` —
you get a crash loop instead of a clean server.

```bash
sed -i '/ones-dot1x\/clients-/d'   "$RADDB_DIR/clients.conf"
sed -i '/ones-dot1x\/authorize-/d' "$RADDB_DIR/mods-config/files/authorize"
```

Only *then* the files:

```bash
rm -f "$RADDB_DIR"/ones-dot1x/clients-*.conf "$RADDB_DIR"/ones-dot1x/authorize-*
```

Both `sed` patterns match the directory prefix, not the fabric name, so this works whatever the old
fabric was called — you do not have to type `fab_8dec` anywhere.

> The dictionary include is deliberately left alone. Its pattern (`ones-dot1x/dictionary.nvidia`)
> is not matched by either `sed`.

#### Step 4 — make sure the dictionary is intact

It is the one thing that carries over, and without it FreeRADIUS cannot send `Nvidia-VRF-Name` at
all — the leaf would get an Accept with no VRF and reject it, because of `dynamic-vrf required`.

```bash
mkdir -p "$RADDB_DIR/ones-dot1x"
cat > "$RADDB_DIR/ones-dot1x/dictionary.nvidia" <<'EOF'
VENDOR Nvidia 5703
BEGIN-VENDOR Nvidia
ATTRIBUTE Nvidia-VRF-Name 2 string
END-VENDOR Nvidia
EOF

grep -q 'ones-dot1x/dictionary.nvidia' "$RADDB_DIR/dictionary" \
  || echo '$INCLUDE ones-dot1x/dictionary.nvidia' >> "$RADDB_DIR/dictionary"
```

Writing it unconditionally is safe — the content is fixed for every fabric.

#### Step 5 — restart and prove the server is clean

```bash
chmod 0644 "$RADDB_DIR"/ones-dot1x/*
docker restart dot1x-radius
sleep 6
docker ps --format '{{.Names}}\t{{.Status}}' | grep dot1x-radius
docker exec dot1x-radius /usr/sbin/freeradius -XC 2>&1 | tail -2
```

Captured 2026-12-10:

```
dot1x-radius	Up 6 seconds
Configuration appears to be OK
```

```bash
python3 $SYNC --status --raddb-dir "$RADDB_DIR"
```

```
generated files  /home/aviz/dot1x-lab/raddb/ones-dot1x
  dictionary.nvidia            present
  (no clients or authorize file — no port can authenticate)

includes         /home/aviz/dot1x-lab/raddb
  dictionary                   line 50   $INCLUDE ones-dot1x/dictionary.nvidia                ok
  clients.conf                 none
  authorize                    none

no problems found
```

**One include, one file.** That is the target state: a running server that knows the Nvidia
attribute, trusts no clients, and holds no rules. Every port will be rejected — which is correct,
and is exactly what step 4.10 of the demo shows.

Steps 3, 4 and 5 together are what `--clean` does, in that order and for every fabric at once.

#### Step 6 — generate the new fabric's rules

Nothing more to do here. Run the demo; at 4.10 the port is locked, and **§5.3** builds
`clients-$FABRIC.conf`, `authorize-$FABRIC` and the two includes from scratch.

If you are not running the demo and just want the server working now, you still need the fabric to
have an 802.1X configuration and at least one allocated server first — endpoint 12 returns
`404 DOT1X_NOT_CONFIGURED` before 4.3, and an empty rule file before 4.8. Then run §5.3 in full.

#### Step 7 — final verification, after §5.3

```bash
# the three includes, all naming the current fabric, authorize on line 1
python3 $SYNC --status --raddb-dir "$RADDB_DIR" --fabric "$FABRIC"
```
```
generated files  /home/aviz/dot1x-lab/raddb/ones-dot1x
  dictionary.nvidia            present
  authorize-hgxfab               245 B  8 rule(s)      mode 644
  clients-hgxfab.conf            492 B  4 client(s)    mode 644

includes         /home/aviz/dot1x-lab/raddb
  dictionary                   line 50   $INCLUDE ones-dot1x/dictionary.nvidia                ok
  clients.conf                 line 289  $INCLUDE ones-dot1x/clients-hgxfab.conf              ok
  authorize                    line 1    $INCLUDE /etc/raddb/ones-dot1x/authorize-hgxfab      ok

no problems found
```

```bash
# the leaves that are now trusted match §1.2
grep ipaddr "$RADDB_DIR/ones-dot1x/clients-$FABRIC.conf"
```
```
    ipaddr    = 192.168.122.5
    ipaddr    = 192.168.122.6
    ipaddr    = 192.168.122.7
    ipaddr    = 192.168.122.11
```

The server actually answering is what `--verify` proved at the end of §5.3; by hand it is:

```bash
docker exec dot1x-radius bash -c \
  'printf "User-Name = \"fabric_user\"\nUser-Password = \"fabric_pass\"\nNAS-Identifier = \"leaf-su00-r0\"\nNAS-Port-Id = \"swp1\"\n" \
   | radclient -x 127.0.0.1:1812 auth testing123'
```
```
Received Access-Accept
    Nvidia-VRF-Name = "Vrfred"
```

All three must agree. If `radclient` says `Access-Accept` and a real port still will not bind, the
problem has moved to the leaf or the supplicant — see §6.

---

#### Serving two fabrics from one RADIUS server

You do not have to migrate at all if both fabrics are live. Clients are keyed by IP address and
rules by `NAS-Identifier` + `NAS-Port-Id`, so two fabrics coexist as long as their leaf addresses
and hostnames do not collide:

```
$INCLUDE ones-dot1x/clients-fabA.conf
$INCLUDE ones-dot1x/clients-fabB.conf
```

Run the sync script once per fabric with a different `--fabric`, into the same `--output-dir` or
the same `--raddb-dir`. A run only ever writes, moves or removes **its own** fabric's include; the
other fabric's lines are left exactly where they are.

Two cautions. Both `authorize` includes must sit above the stock `DEFAULT` entry, and the one
listed **first** wins for any request both could match — which is why identical leaf hostnames
across fabrics are a trap, and why each run puts its own include on line 1. And
`--restart-command` on two syncs will restart the server twice; drop it from all but the last, or
let `--interval` handle it.

`--clean` is the exception: it strips **every** fabric, by design. On a server that serves two
fabrics, remove one by hand rather than cleaning both away.

---

## 6. Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| curl hangs or `Connection refused` | wrong port — `8089` is not published | use `8443` |
| `401` on every call | token expired (24 h) | re-mint, §1.3 |
| `403 PERMISSION_DENIED` on tenant create | token lacks `fabric.tenancy` | re-mint with every permission, §1.3 |
| `502 SWITCH_UNREACHABLE` on any write | a leaf's NVUE API (`:8765`) is down | no fast fix — skip the step. Pre-flight check 3 prevents this |
| `409 OPERATION_IN_PROGRESS` | a dot1x job or tenant allocation is still running | wait; allocation takes about a minute |
| `428 PRECONDITION_REQUIRED` | `If-Match` missing on a write to an existing configuration | add `-H 'If-Match: "<version>"'` |
| `412 PRECONDITION_FAILED` | the stored version moved | re-read endpoint 1 and retry with the new ETag |
| `409 DISRUPTION_NOT_ACKNOWLEDGED` | a disruptive field changed while a dynamic tenant exists | add `?acknowledgeDisruption=true` |
| `400 MAX_GPUS_INVALID` | `maxGpusAllowed` > servers × 8 | lower it |
| `409 GPUS_ALLOCATED` on tenant delete | the tenant still holds servers | release them first |
| `409 DYNAMIC_TENANTS_EXIST` on config delete | a dynamic tenant still exists | delete the tenant first |
| Anything at all wrong on the RADIUS side | — | **start here:** `python3 $SYNC --status --raddb-dir "$RADDB_DIR" --fabric "$FABRIC"` names the fault |
| Host never reaches `bound` | no RADIUS rule, or FreeRADIUS did not restart | `docker ps \| grep radius`; `Restarting` means the file-mode problem — §5.7 |
| Every port `rejected`, RADIUS log silent | clients file still lists the old fabric's leaf IPs | `--clean`, then re-run §5.3 — §5.8 |
| `dot1x-radius` stuck in `Restarting (1)` after a lab rebuild | an `$INCLUDE` points at a deleted file | `--status` names it; `--clean` removes it — §5.8 step 3 |
| Session state `rejected` | RADIUS has no rule for that `NAS-Identifier` + `NAS-Port-Id` | re-run §5.3; `--verify` says whether the server or the switch is at fault |
| Session stuck in the old VRF | FreeRADIUS was reloaded, not restarted | `docker restart dot1x-radius` |
| Supplicant not running on a rail | unit not enabled | `sudo systemctl status dot1x@ens4` on the host; `sudo setup-supplicant.sh` re-enables every rail (§2) |
| Supplicant missing on a whole host | host never set up, or rebuilt | `sudo setup-supplicant.sh --dns '192.168.122.1 8.8.8.8'` — [tools/dot1x-supplicant/](../../tools/dot1x-supplicant/README.md) |
| Cross-rail ping fails | the spine planes are not interconnected | by design in a rail-optimised fabric; not a fault |

Single most useful recovery command when the fabric looks wrong but ONES looks right:

```bash
curl -sk -X POST https://10.4.5.129:8443/fabrics/hgxfab/dot1x/config/sync \
  -H "Authorization: Bearer $TOKEN" | jq
```

---

## 7. Measured timings

| Operation | Time |
|---|---|
| `PUT /dot1x/config` (4 leaves) | 17 s |
| `PATCH /tenants/red` allocate, 1 server | 60 s |
| `PATCH /tenants/red` release, 1 server | 26 s |
| `DELETE /dot1x/config` | 13 s |
| Host binds after a RADIUS rule appears | within the 60 s re-auth interval |
| Released port fails re-authentication | about 40 s after the RADIUS restart |

Leaves are configured in parallel, except for disruptive jobs, which run one leaf at a time.

Budget **25 minutes** for 4.1 → 4.15 with explanation, of which about 3 minutes is waiting.
