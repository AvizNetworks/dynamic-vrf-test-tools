#!/bin/bash
# sessions.sh
#
# Switch-side 802.1X session table: every leaf x every GPU port, read straight from
# the switch with `nv show interface <port> dot1x`. Use this to confirm what the
# hardware believes, independently of what the ONES API reports.
#
# Columns: <leaf ip> <port> <supplicant MAC> <status> <username> <VRF>
# The leaf IP and port are labels injected by this script's own loops -- the switch
# does not report them.
#
# Column note: `nv show` prints a fixed-width table but leaves empty cells blank, so
# whitespace splitting cannot be trusted positionally. Two cases bite:
#   * the Vlan cell is always empty, shifting the VRF from $7 to $6;
#   * an unauthenticated port reports `NOT AUTHORIZED` -- two tokens -- shifting
#     everything after it by one more.
# So the status is normalised to a single token first, and the VRF is found by name
# (tenant VRFs are always `Vrf<tenant>`) rather than by position.

set -u
: "${LEAVES:?set LEAVES (see lab.env.example)}"
: "${SWITCH_PW:?set SWITCH_PW}"
SSHOPT="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=8"
for ip in $LEAVES; do
  for p in ${LEAF_PORTS:-swp1 swp2}; do
    out=$(sshpass -p "$SWITCH_PW" ssh $SSHOPT "${SWITCH_USER:-cumulus}@$ip" \
            "nv show interface $p dot1x 2>/dev/null" </dev/null 2>/dev/null \
          | grep -E '^\s+[0-9a-f]{2}:')
    if [ -z "$out" ]; then
      printf "%-16s %-5s  (no session)\n" "$ip" "$p"
    else
      echo "$out" | awk -v l="$ip" -v p="$p" \
        '{ gsub(/NOT AUTHORIZED/, "NOT_AUTHORIZED")
           vrf = "-"; for (i = 5; i <= NF; i++) if ($i ~ /^Vrf/) vrf = $i
           printf "%-16s %-5s  %-18s %-15s %-12s %s\n", l, p, $1, $4, $5, vrf }'
    fi
  done
done
