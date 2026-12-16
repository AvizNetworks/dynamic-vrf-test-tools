#!/usr/bin/env python3
"""Run commands on a switch through its GNS3 telnet console.

    ./console.py <console-port> "nv show system" "ip -br addr"

The way in when SSH and the NVUE API are both dead -- which is exactly the state a
switch reaches when nvued's generated nginx files get truncated to zero bytes, or
when the VM is wedged. Console ports come from the GNS3 node list.

Credentials come from SWITCH_USER / SWITCH_PW (see lab.env.example); the first-boot
password is tried as a fallback.
"""
import os, sys, telnetlib, time

if len(sys.argv) < 2:
    sys.exit("usage: console.py <console-port> [command ...]")
port, cmds = int(sys.argv[1]), sys.argv[2:]
user = os.environ.get("SWITCH_USER", "cumulus")
passwords = [p for p in (os.environ.get("SWITCH_PW"), "cumulus") if p]

tn = telnetlib.Telnet("127.0.0.1", port, timeout=10)

def rd(t=3):
    time.sleep(t)
    try:
        return tn.read_very_eager().decode(errors="replace")
    except Exception:
        return ""

tn.write(b"\n")
out = rd(2)
print("---- initial prompt ----")
print(out[-800:])

if "login:" in out.lower():
    for pw in passwords:
        tn.write(user.encode() + b"\n"); rd(2)
        tn.write(pw.encode() + b"\n"); o = rd(4)
        print(f"---- login attempt ({user}) ----")
        print(o[-600:])
        if "incorrect" not in o.lower() and "login:" not in o.lower():
            break

for c in cmds:
    tn.write(c.encode() + b"\n")
    print(f"\n===== $ {c} =====")
    print(rd(5))
tn.close()
