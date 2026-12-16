#!/usr/bin/env python3
"""Live 802.1X sessions from the ONES API.

    ./sess.py            # whole fabric
    ./sess.py red        # one tenant

Shows expected-vs-actual VRF, which is how a `vrf_mismatch` shows up. Pair it with
sessions.sh: that reads the switch directly, this reads what ONES believes.

Config comes from the environment (see lab.env.example): ONES_URL, FABRIC,
ONES_TOKEN_FILE.
"""
import json, os, ssl, sys, urllib.request

ones = os.environ.get("ONES_URL", "https://127.0.0.1:8443").rstrip("/")
fabric = os.environ.get("FABRIC") or sys.exit("set FABRIC")
token_file = os.environ.get("ONES_TOKEN_FILE") or sys.exit("set ONES_TOKEN_FILE")
tenant = sys.argv[1] if len(sys.argv) > 1 else None

path = f"tenants/{tenant}/dot1x/sessions" if tenant else "dot1x/sessions"
req = urllib.request.Request(
    f"{ones}/fabrics/{fabric}/{path}",
    headers={"Authorization": "Bearer " + open(token_file).read().strip()},
)
ctx = ssl._create_unverified_context()  # ONES serves a self-signed certificate
try:
    with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
        sessions = json.load(r)["data"]["sessions"]
except urllib.error.HTTPError as e:
    # A fabric with no 802.1X configuration answers 404 DOT1X_NOT_CONFIGURED, and a
    # tenant with none answers 404 too. Those are ordinary states, not crashes.
    try:
        err = json.load(e)["error"]
        sys.exit(f"HTTP {e.code} {err['code']}: {err['detail']}")
    except (ValueError, KeyError):
        sys.exit(f"HTTP {e.code}: {e.reason}")

if not sessions:
    print("no sessions")
    raise SystemExit(0)

hdr = (f"{'leaf':18}{'port':6}{'tenant':8}{'state':19}"
       f"{'actualVrf':11}{'expectedVrf':13}session-id")
print(hdr)
print("-" * len(hdr))
for s in sessions:
    # Under fabric-wide scope a port that belongs to no tenant still authenticates. Such a
    # session has no tenantName and no expectedVrf, and its state is `unallocated_*`.
    tenant = s.get("tenantName") or "-"
    expected = s.get("expectedVrf")
    flag = "" if expected is None or s.get("actualVrf") == expected else "   <-- MISMATCH"
    print(f"{s['hostname']:18}{s['interface']:6}{tenant:8}{s['state']:19}"
          f"{str(s.get('actualVrf')):11}{str(expected):13}{s['sessionId']}{flag}")
print(f"\ncount: {len(sessions)}")
