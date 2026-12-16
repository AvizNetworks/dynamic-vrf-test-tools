#!/bin/bash
# grab.sh <tag> [outdir]
#
# Snapshots `nv config show -o commands` from every east-west leaf into
# <outdir>/<leaf-ip>.<tag>.txt, then prints a one-line summary per leaf.
#
# Take a snapshot before and after any allocation, release or config change and diff
# them. That diff is the only reliable evidence of what ONES actually pushed.
#
#   ./grab.sh before && <do the thing> && ./grab.sh after
#   diff out/192.168.122.7.before.txt out/192.168.122.7.after.txt

set -u
tag="${1:?usage: $0 <tag> [outdir]}"; out="${2:-./leafcfg}"
: "${LEAVES:?set LEAVES (see lab.env.example)}"
: "${SWITCH_PW:?set SWITCH_PW}"
mkdir -p "$out"
SSHOPT="-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=12"
for ip in $LEAVES; do
  f="$out/$ip.$tag.txt"
  sshpass -p "$SWITCH_PW" ssh $SSHOPT "${SWITCH_USER:-cumulus}@$ip" \
      "nv config show -o commands 2>/dev/null" </dev/null >"$f" 2>/dev/null
  printf "%-16s %5s lines  dot1x=%-3s tenant-vrf=%s\n" "$ip" \
      "$(wc -l <"$f")" "$(grep -c dot1x "$f")" \
      "$(grep -oE 'vrf Vrf[A-Za-z0-9_-]+' "$f" | sort -u | tr '\n' ',' | sed 's/,$//')"
done
