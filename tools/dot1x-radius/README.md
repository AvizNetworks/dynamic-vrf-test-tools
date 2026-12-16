# ones_radius_sync.py — FreeRADIUS files from an ONES fabric

ONES decides which tenant each leaf port belongs to. It does not configure the RADIUS server.
This script reads the fabric's RADIUS export from ONES and writes the FreeRADIUS files that make
the server answer each port with its tenant's VRF. Run it on the RADIUS server.

Requirements: Python 3.8 or later (standard library only), FreeRADIUS 3, network access to ONES.

## What it writes

In `--output-dir`, for fabric `fab1`:

| File | Content |
|---|---|
| `dictionary.nvidia` | Vendor 5703, attribute 2 `Nvidia-VRF-Name`. |
| `clients-fab1.conf` | One `client` block per east-west leaf, with the shared secret. |
| `authorize-fab1` | One rule per allocated port: leaf + port → `Nvidia-VRF-Name`. A port with no rule is rejected. |
| `.state-fab1.json` | The last export and its `ETag`. It holds no secret. |

The first three files hold the shared secret or the supplicant password. They are written with
mode `0640`. Give the directory to the FreeRADIUS group and to nobody else.

## One command

Give `--raddb-dir` and the script does the whole job — generate, wire, check, restart, prove:

```bash
./ones_radius_sync.py \
  --ones-url https://ones.example.com --fabric fab1 \
  --raddb-dir /etc/raddb --identity fabric_user \
  --token-file /etc/ones/token --secret-file /etc/ones/radius-secret \
  --password-file /etc/ones/supplicant-password \
  --check-command 'freeradius -XC' \
  --restart-command 'systemctl restart freeradius' \
  --verify
```

| Step it takes | Flag |
|---|---|
| read the export and write the three files | always |
| create `<raddb>/ones-dot1x` and default `--output-dir` to it | `--raddb-dir` |
| write and repair the three `$INCLUDE` lines | `--raddb-dir` |
| set the file mode the server needs | `--file-mode` |
| refuse to restart onto a configuration FreeRADIUS rejects, and put every file back | `--check-command` |
| restart, only when something actually changed | `--restart-command` |
| ask the running server for a real port and check the VRF it answers | `--verify` |

Nothing is done twice: a second run with nothing to do reports `no change` and leaves the server
alone.

## The includes

FreeRADIUS reads the generated files only through three `$INCLUDE` lines, and they are not
symmetrical. `--raddb-dir` writes all three and keeps them right; this is what it maintains, and
what to write by hand without it:

```bash
install -d -m 0750 -g radius /etc/raddb/ones-dot1x
echo '$INCLUDE ones-dot1x/dictionary.nvidia'            >> /etc/raddb/dictionary
echo '$INCLUDE ones-dot1x/clients-fab1.conf'            >> /etc/raddb/clients.conf
sed -i '1i $INCLUDE /etc/raddb/ones-dot1x/authorize-fab1' /etc/raddb/mods-config/files/authorize
```

| File | Path form | Why |
|---|---|---|
| `dictionary`, `clients.conf` | relative to the raddb root | they are read from the root |
| `mods-config/files/authorize` | absolute, **and the first line** | the file's own directory is three levels down, so a relative path misses; and FreeRADIUS uses the first rule that matches, while the stock file ends with a catch-all `DEFAULT` |

The absolute path is the **container's** view of the tree when FreeRADIUS runs in a container —
`--container-raddb` sets it (default `/etc/raddb`).

Other fabrics' includes are never touched: one server can serve several fabrics, and only this
fabric's own line is a run's business.

## Permissions

The generated files are written `0640` because they hold the shared secret and the supplicant
password. FreeRADIUS runs as its own user (`freerad` or `radiusd`), so give that user's group the
directory, or the server dies at startup with a permission error — `docker ps` then shows only
`Restarting (1)`.

Where that is not practical — a container lab bind-mounting a user's directory — pass
`--file-mode 0644` instead of running `chmod` after every sync.

`--check-command` catches this before it bites: it runs FreeRADIUS's own configuration check after
writing, and if the server would not start, every file this run touched goes back as it was and no
restart happens.

The EAP method, accounting and reachability (design section 11, items 5 to 7) are not set up by
this script.

## Seeing what is on the server, and resetting it

```bash
./ones_radius_sync.py --status --raddb-dir /etc/raddb --fabric fab1
```

Prints the generated files (rules and clients in each), the three includes with the line they are
on, and the faults: a dangling include that will stop the server from starting, an authorize
include below the stock `DEFAULT`, a generated file nothing includes, a fabric that is not wired
in. Exit status is 1 when it found any. It contacts nothing and changes nothing.

```bash
./ones_radius_sync.py --clean --raddb-dir /etc/raddb \
  --check-command 'freeradius -XC' --restart-command 'systemctl restart freeradius'
```

Takes the server back to before any fabric was wired in: every fabric's `clients-*` and
`authorize-*` file and include removed, the dictionary kept — and written if missing, since it is
the same for every fabric and nothing can answer with a VRF without it. The includes go **before**
the files, because an `$INCLUDE` naming a file that is gone is fatal at startup.

Use it when a RADIUS server has outlived the fabric it was configured for. Its symptoms are
silent: RADIUS drops packets from clients it does not recognise without logging them, so the leaf
sees no reply, the host never binds, and the log is empty. Add `--dry-run` to see what it would
remove.

## Restart FreeRADIUS, never reload it

**A reload does not apply rule changes.** `systemctl reload freeradius`, `radiusd -HUP` and any
other SIGHUP re-read the server configuration but not the `files` module's rules. The server keeps
answering from the rules it loaded at start-up, logs nothing, and reports success.

Measured on FreeRADIUS 3.2.3, changing one port's VRF on disk and asking for that port:

| After | Answer |
|---|---|
| `SIGHUP` to the server | `Nvidia-VRF-Name = "Vrfred"` — the **old** rule |
| `SIGHUP` to PID 1 | `Nvidia-VRF-Name = "Vrfred"` — the **old** rule |
| **restart** | `Nvidia-VRF-Name = "VrfPROOF"` — the new rule |

Why it matters: after a release or a re-allocation the server would keep returning the **previous
tenant's VRF** for that port. Under fabric-wide scope a released port keeps 802.1X, so its host
re-authenticates within `reauthenticationInterval` and would be put back into the tenant it was
just removed from.

So pass a **restart** to `--restart-command`. The old spelling `--reload-command` is still accepted
and does the same thing; it is kept only so existing invocations do not break.

## Running it

Secrets come from files or environment variables, never from the command line.

| Value | File option | Environment variable |
|---|---|---|
| ONES bearer token | `--token-file` | `ONES_TOKEN` |
| RADIUS shared secret (the one given to ONES) | `--secret-file` | `DOT1X_SHARED_SECRET` |
| Supplicant password | `--password-file` | `DOT1X_PASSWORD` |
| Supplicant user name (not secret) | `--identity` | `DOT1X_IDENTITY` |

```bash
./ones_radius_sync.py \
  --ones-url https://ones.example.com --fabric fab1 \
  --raddb-dir /etc/raddb --identity fabric_user \
  --token-file /etc/ones/token --secret-file /etc/ones/radius-secret \
  --password-file /etc/ones/supplicant-password \
  --restart-command 'systemctl restart freeradius' \
  --interval 10
```

- Without `--interval` the script runs once and exits: 0 on success, 1 when the run failed,
  2 when its own options or secrets are wrong. Use this form with cron or a systemd timer.
- With `--interval N` it keeps running and checks every N seconds. An unchanged export costs one
  small request (`If-None-Match` → `304`). This is the form that needs no steps at all: an
  allocation reaches the server on its own.
- `--dry-run` reports which files and includes would change and writes nothing.
- `--ca-file` names the CA of the ONES certificate. `--insecure` skips the check (lab only).
- `--output-dir` still works on its own, without `--raddb-dir`, and then the includes are yours to
  maintain. Every option added since is opt-in; nothing changes for an existing invocation.

`--verify` asks the running server the same question a leaf will ask — the first allocated port in
the export, or `--verify-port leaf:swp1` — and checks both the `Access-Accept` and the VRF in it.
That separates *the rules are wrong* from *the switch or the supplicant is wrong*, which look
identical from the fabric. `--verify-prefix` says how to reach `radclient`, for example
`'docker exec -i dot1x-radius'`; the `-i` matters, because the request goes in on stdin. The shared
secret is passed to `radclient` through a file (`-S`), never on its command line.

## Behaviour to know

- **The files change only as a whole.** The script validates the complete export, then replaces
  each file atomically, then restarts FreeRADIUS. If ONES cannot be reached or the export is refused, the old
  files stay and FreeRADIUS keeps answering from them.
- **An export with a strange name is refused completely.** Hostnames, port names and VRF names
  may hold letters, digits and `. _ : / -` only. A port mapped twice is also refused.
- **A failed restart is retried on the next run.**
- **A new include counts as a change.** The files can be perfectly right while nothing reads them;
  wiring one in therefore restarts the server too.
- **A failed `--check-command` changes nothing at all.** Files written in that run go back to
  their previous content and mode, files it created are removed, includes are restored, and
  FreeRADIUS is left running on what it already had.
- **Local changes are picked up.** A new password or secret, or a generated file that was edited
  or deleted, is corrected on the next run even when the export has not changed.
- **Delay after an allocation.** A host on a newly allocated port is rejected until the script
  has run and FreeRADIUS has restarted. It then binds at its next attempt (12 s in the lab).
- **Delay after a release under fabric-wide scope.** The released port keeps 802.1X, and ONES
  de-authenticates it at once. If the script has not run yet and the tenant's VRF is still on the
  leaf, the host can bind again. It then stays bound until the next re-authentication after the
  rule is gone (`reauthenticationInterval`, 60 s by default).
  `GET /dot1x/sessions?state=unallocated_bound` shows such ports. Keep the interval short. Under
  per-tenant scope ONES removes 802.1X from a released port, so this does not arise.

## Tests

```bash
python3 -m unittest -v        # in this directory; uses a fake ONES on localhost
```

The generated files were also loaded into FreeRADIUS 3 (`radiusd -C`, then `radclient`): a mapped
port got `Access-Accept` with `Nvidia-VRF-Name`, an unmapped port and a wrong password got
`Access-Reject`. That check used PAP; the lab hosts use EAP-MD5.

The one-command form was run end to end against a FreeRADIUS 3.2.3 container on a copy of a real
raddb tree: first sync wrote both includes and verified `Access-Accept` with the right VRF;
re-allocating to another tenant propagated and the released port became `Access-Reject`;
`--file-mode 0600` made the configuration check fail, and the rollback left the previous rules in
place with the server still answering; `--clean` returned the tree to one include and one file.
