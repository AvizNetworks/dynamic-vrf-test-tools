# setup-supplicant.sh — 802.1X supplicants on an Ubuntu GPU host

One `wpa_supplicant` per fabric rail, supervised by systemd and enabled at boot. This is the host
half of the 802.1X demo: ONES configures the leaves, `tools/dot1x-radius/ones_radius_sync.py`
configures the RADIUS server, and this configures the server that authenticates.

It is the procedure from
[docs/dot1x-tenant-allocation/supplicant-setup-transcript.md](../../docs/dot1x-tenant-allocation/supplicant-setup-transcript.md),
run end to end instead of by hand.

Requirements: Ubuntu (22.04 / 24.04 tested), systemd, root or passwordless `sudo`.

## Use

```bash
sudo ./setup-supplicant.sh                              # discover rails, install, enable, verify
sudo ./setup-supplicant.sh --dns '192.168.122.1 8.8.8.8'  # host with no working resolver
sudo ./setup-supplicant.sh --rails ens4,ens7,ens8,ens11   # skip discovery
./setup-supplicant.sh --verify                          # report state, change nothing
./setup-supplicant.sh --dry-run                         # print what would change
```

It is idempotent — a second run reports `already correct` and changes nothing. Run it again after
recabling; add `--prune` to disable instances for interfaces that are no longer rails.

| Option | |
|---|---|
| `--identity NAME` | EAP identity, default `fabric_user` |
| `--password PASS` / `--password-file PATH` | EAP password, default `fabric_pass` |
| `--eap METHOD` | default `MD5` |
| `--rails a,b,c` | configure exactly these, skipping discovery |
| `--rail-prefix REGEX` | discover rails by IPv4 address, default `^172[.]` |
| `--dns "A B"` | set `DNS=` in `/etc/systemd/resolved.conf` and restart it |
| `--prune` | disable `dot1x@` instances for interfaces that are no longer rails |
| `--verify` / `--dry-run` | report only |

The identity and password **must match the RADIUS `authorize` rules** generated for the fabric.
Both default to the lab's `fabric_user` / `fabric_pass`.

## What it leaves on the host

| Path | |
|---|---|
| `/etc/wpa_supplicant/wired.conf` | `key_mgmt=IEEE8021X`, `eap=MD5`, the identity and password. Mode `0600`, root-owned — it holds a cleartext password. |
| `/etc/systemd/system/dot1x@.service` | `wpa_supplicant -D wired -i %i`, `Restart=always`, `RestartSec=5` |
| `dot1x@<rail>.service` | one enabled instance per rail |
| `wpa_supplicant.service` | masked — the stock unit is wireless-oriented and competes for the interfaces |
| `/etc/hosts` | `127.0.1.1` set to this host's name, so `sudo` stops paying a DNS timeout |

## Rails

A rail is an interface **holding a fabric address** (`172.*` by default). Deriving rails as "every
`en*` except management" is wrong: on one lab host it returned 15 interfaces, 7 of them uncabled.
Pass `--rail-prefix` for a fabric addressed out of another range, or `--rails` to be explicit.

Container and virtual interfaces are dropped by name (`docker*`, `br-*`, `veth*`, `virbr*`,
`bond*`, `vlan*`, `tun*`, `tap*`, `lo`) — `docker0` is `172.17.0.1` and matches the address filter
otherwise. On a host with its own bridging, check the printed list, or pass `--rails`.

## Reading the verify output

```
  ens4     active   enabled   ens4: Associated with 01:80:c2:00:00:03
```

`Associated with 01:80:c2:00:00:03` — the 802.1X PAE group address — means the supplicant is
emitting EAPOL and waiting for a challenge. With no 802.1X on the leaves yet, that is the correct
final state; there is **no** `CTRL-EVENT-EAP-SUCCESS` until the fabric configuration is applied and
the server is allocated to a tenant. After that, hosts authenticate with no action on the host.

## Several hosts

Run it on each. `sudo` over SSH needs `-S` or `-t` — without either it fails *silently* and looks
like it worked:

```bash
for ip in 192.168.122.8 192.168.122.9 192.168.122.10; do
  echo "== $ip"
  sshpass -p "$HOST_PW" scp -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      setup-supplicant.sh ubuntu@$ip:/tmp/
  sshpass -p "$HOST_PW" ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null ubuntu@$ip \
      "chmod +x /tmp/setup-supplicant.sh && echo '$HOST_PW' | sudo -S -v && \
       sudo /tmp/setup-supplicant.sh --dns '192.168.122.1 8.8.8.8'"
done
```

A stale `known_hosts` entry silently disables password auth and reports `Permission denied`, which
reads as a wrong password — hence `StrictHostKeyChecking=no` and `UserKnownHostsFile=/dev/null`.

## Troubleshooting

| Symptom | |
|---|---|
| `install failed — check DNS` | the host has only the `127.0.0.53` stub with no upstream. Rerun with `--dns`. |
| `no rails found` | the fabric is not addressed out of `172.`; pass `--rail-prefix` or `--rails`. |
| unit flapping, `Restart=always` loops | the interface named by the instance does not exist; `--prune`. |
| supplicants up, no `EAP-SUCCESS` | expected until the fabric is configured and the server allocated. After that, see the demo runbook §6. |
