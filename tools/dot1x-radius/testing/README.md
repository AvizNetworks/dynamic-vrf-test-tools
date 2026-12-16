# 802.1X lab testing helpers

Small tools used to run the 802.1X dynamic tenant allocation tests against a deployed
fabric. They produced [api-test-phase7.md](../../../docs/dot1x-tenant-allocation/api-test-phase7.md)
(per-tenant scope) and [api-test-phase8.md](../../../docs/dot1x-tenant-allocation/api-test-phase8.md)
(fabric-wide scope), with their full command transcripts.

`ones_radius_sync.py` in the parent directory is the real deliverable — it generates the
FreeRADIUS files from a fabric's RADIUS export. **These are test aids, not product code.**

## Setup

```bash
cp lab.env.example ~/dot1x-lab/lab.env   # edit it: IPs, fabric name, credentials
chmod 600 ~/dot1x-lab/lab.env
source ~/dot1x-lab/lab.env
```

`lab.env` holds credentials, so keep it **outside the repo**. `.gitignore` refuses it here
as a backstop.

The bearer token is a self-signed HS256 JWT: mint it from the `jwtEncoder` field of
`/app/certs/shared-common.json` inside the `ones-fm` container, with **every** permission —
tenant create and allocate need `fabric.tenancy`, which the dot1x endpoints do not.

## The tools

| Tool | What it does |
|---|---|
| `grab.sh <tag> [outdir]` | Snapshots `nv config show -o commands` from every east-west leaf. Run before and after an operation and diff — that diff is the only reliable evidence of what ONES actually pushed. |
| `sessions.sh` | 802.1X session table read **straight from the switches**. What the hardware believes. |
| `sess.py [tenant]` | The same view **from the ONES API**, with expected-vs-actual VRF. Disagreement between this and `sessions.sh` is the interesting case. |
| `log.sh "<desc>" <cmd...>` | Runs a command and appends it **and its verbatim output** to `$TRANSCRIPT`, redacting the token and passwords. |
| `console.py <port> [cmd...]` | Runs commands over a switch's GNS3 telnet console — the way in when SSH *and* the NVUE API are both dead. |
| `nvue-reference/` | Known-good `nvue_tls.conf` and `nvue_mtls.conf`. See "Repairing NVUE" below. |

### A typical run

```bash
source ~/dot1x-lab/lab.env
export TRANSCRIPT=./run.md

./grab.sh before
./log.sh "allocate the server" curl -sk -X PATCH "$ONES_URL/fabrics/$FABRIC/tenants/red" \
    -H "Authorization: Bearer $(cat $ONES_TOKEN_FILE)" -H 'Content-Type: application/json' \
    -d '{"operation":"ADD","servers":[{"serverName":"su00-rack00-node00","shared":false}]}'
./grab.sh after
diff leafcfg/192.168.122.7.before.txt leafcfg/192.168.122.7.after.txt
./sessions.sh
```

## Things that cost real time

- **Write transcript headings that describe the result, not your expectation.** Several phase 7
  headings were written before their command ran and ended up contradicting their own output.
  They had to be corrected afterwards.
- **`ping` always prints the words "packet loss"** — it is the name of the statistic. Read the
  number in front of it.
- **`nv show interface <port> dot1x` prints a fixed-width table with blank empty cells**, so
  field positions cannot be trusted. The empty `Vlan` cell moves the VRF from `$7` to `$6`, and an
  unauthenticated port reports **`NOT AUTHORIZED`** — two tokens — which moves everything after it
  one further. `sessions.sh` normalises the status and finds the VRF by name (`^Vrf`).
- **A fabric-wide session on an unallocated port has no `tenantName` and no `expectedVrf`.** Its
  state is `unallocated_bound`. `sess.py` handles that; anything else parsing the sessions API
  must too.
- **`sudo` over SSH on these switches needs a password.** Without `-t` or `sudo -S` it fails
  *silently*, which looks exactly like a command that ran and did nothing. Two phase 7 setup
  attempts were lost to this.
- **Stale `known_hosts` silently disables SSH password auth** with a misleading MITM warning.
  All these scripts pass `-o UserKnownHostsFile=/dev/null`.
- **Rail-optimised fabrics have separate spine planes.** A rail on plane p0 cannot reach a p1
  leaf. That is not a defect; do not read it as one.

## FreeRADIUS

The server runs as container `dot1x-radius` on the host network, with its config tree
bind-mounted from `$RADDB_DIR`:

```bash
docker run -d --name dot1x-radius --restart unless-stopped --network host \
  -v "$RADDB_DIR":/etc/raddb freeradius/freeradius-server:3.2.3 radiusd -f -l stdout
```

Keep `$RADDB_DIR` on durable storage. It once lived in a temporary scratch directory, which
would have taken the whole server with it.

After `ones_radius_sync.py` writes new rules:

- **Restart the container; do not SIGHUP it.** The documented reload is a no-op for rule
  changes (Defect 2) — stale rules keep being served.
- **`chmod 0644` the generated files.** The script writes `0640`, which the container's
  `freerad` user cannot read. Miss this and FreeRADIUS crash-loops: `docker ps` shows
  `Restarting (1)` and the only clue is in `docker logs` —
  `Could not open included file …: Permission denied`.
- **`--restart-command` is not a shell.** It is split with `shlex`, so `cmd-a && cmd-b` passes
  `&&` to `cmd-a` as an argument. Wrap a chain in a script if you need one.

Check it answers with the right VRF:

```bash
docker exec dot1x-radius bash -c 'printf "User-Name = \"fabric_user\"\nUser-Password = \"...\"\n\
NAS-Identifier = \"leaf-p0-su00-r0\"\nNAS-Port-Id = \"swp1\"\n" | radclient -x 127.0.0.1:1812 auth <secret>'
# -> Access-Accept ... Nvidia-VRF-Name = "Vrfred"
```

## Repairing NVUE

If nvued's four generated nginx files are truncated to zero bytes, nothing binds to `:8765`
while `nvued`, `nginx` and `nginx -t` all report healthy — an empty `$INCLUDE` is still valid.
ONES then fails with `Connection refused :8765`.

Regenerate what you can (`nv set system api state disabled` / `enabled`, then the same with
`port 8766` / `8765`, each followed by `nv config apply -y`), then copy the two TLS files from
`nvue-reference/` — they are byte-identical across switches:

```bash
sudo install -o nvue -g nvue -m 600 nvue_tls.conf nvue_mtls.conf /etc/nginx/
sudo systemctl restart nginx
curl -sk https://<leaf>:8765/nvue_v1/   # healthy = HTTP 401
```
