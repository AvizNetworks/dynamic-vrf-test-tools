#!/usr/bin/env bash
# Preflight for the 802.1X end-to-end suite.
#
# Proves the bed is fit to run against before a single test starts, and repairs what it safely
# can. Checks, in order:
#
#   1. a fresh ONES token, minted for this run with a long expiry
#   2. the fabric exists and is Deployed            (the fabric is an input)
#   3. the fabric is clean — zero tenants
#   4. every switch of that fabric is reachable (ping, NVUE API, SSH, nothing staged)
#   5. FreeRADIUS is up and in sync with this fabric's generated files
#   6. wpa_supplicant is installed and running on every rail of every host
#   7. no GNS3 link is left suspended by an interrupted run
#
# Usage:
#   ./preflight.sh                        # fabric from testbed.yaml
#   ./preflight.sh -f hgx17               # explicit fabric
#   ./preflight.sh -f hgx17 -- <pytest args...>    # check, then run with the env set
#
# Exits non-zero on the first thing that would make a run meaningless.

set -uo pipefail
cd "$(dirname "$0")"

TOKEN_DAYS="${PREFLIGHT_TOKEN_DAYS:-14}"
FABRIC_ARG=""
while [ $# -gt 0 ]; do
  case "$1" in
    -f|--fabric) FABRIC_ARG="${2:-}"; shift 2 ;;
    -d|--token-days) TOKEN_DAYS="${2:-14}"; shift 2 ;;
    --) shift; break ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

RED=$'\033[31m'; GRN=$'\033[32m'; YLW=$'\033[33m'; RST=$'\033[0m'
fail=0
ok()   { printf "  ${GRN}ok${RST}   %s\n" "$*"; }
bad()  { printf "  ${RED}FAIL${RST} %s\n" "$*"; fail=$((fail+1)); }
warn() { printf "  ${YLW}warn${RST} %s\n" "$*"; }
head_() { printf "\n== %s ==\n" "$*"; }
psql_() { docker exec ones-fm-db psql -U postgres -d ones_fm -t -A -F'|' -c "$1" 2>/dev/null; }

# ---------------------------------------------------------------- environment
head_ "environment"
[ -f lab.env ] || { bad "lab.env missing — copy lab.env.example and fill it in"; exit 1; }
# shellcheck disable=SC1091
. ./lab.env
for v in ONES_URL ONES_TOKEN_FILE LEAF_USER LEAF_PASSWORD HOST_USER HOST_PASSWORD \
         DOT1X_SHARED_SECRET DOT1X_IDENTITY DOT1X_PASSWORD RADDB_DIR RADIUS_OUTPUT_DIR; do
  [ -n "${!v:-}" ] || bad "$v is unset"
done
[ $fail -gt 0 ] && { printf "\n${RED}preflight failed: environment${RST}\n"; exit 1; }
ok "lab.env sourced, all required variables set"

# ---------------------------------------------------------------- fabric (input)
head_ "fabric"
TB_FABRIC=$(python3 -c "import yaml;print(yaml.safe_load(open('testbed.yaml'))['fabric'])" 2>/dev/null)
FABRIC="${FABRIC_ARG:-$TB_FABRIC}"
[ -n "$FABRIC" ] || { bad "no fabric given and testbed.yaml has none"; exit 1; }
ok "fabric = ${FABRIC}$([ -n "$FABRIC_ARG" ] && echo ' (from -f)' || echo ' (from testbed.yaml)')"
# The suite always drives testbed.yaml's fabric; a mismatch would check one bed and test another.
if [ "$FABRIC" != "$TB_FABRIC" ]; then
  bad "testbed.yaml names '${TB_FABRIC}' but -f said '${FABRIC}' — the suite would run against ${TB_FABRIC}"
fi

row=$(psql_ "select status, orchestration_status, is_ones_controlled, ew_tenant_aware, node_type
             from fabrics where name='${FABRIC}';")
if [ -z "$row" ]; then
  bad "fabric '${FABRIC}' does not exist in ONES"
else
  IFS='|' read -r fstatus forch fones fewaware fnode <<<"$row"
  if [ "$fstatus" = "Deployed" ]; then ok "status Deployed"; else bad "status is '${fstatus}', not Deployed"; fi
  # Exactly Dot1xFabricGate.DEPLOYED_STATES — anything else is refused FABRIC_NOT_DEPLOYED.
  # VALIDATE_ONLY_SUCCESS is the trap: a "Check Topology" / validate-only Day-1 upload from the
  # UI leaves the fabric there, and every 802.1X write fails until it is really deployed again.
  case "$forch" in
    VERIFICATION_SUCCESS|CONFIG_SUCCESS|VERIFICATION_FAILED) ok "orchestration ${forch}" ;;
    VALIDATE_ONLY_SUCCESS)
      bad "orchestration_status=VALIDATE_ONLY_SUCCESS — a validate-only deploy left ${FABRIC} un-deployed; re-deploy it before running" ;;
    *) bad "orchestration_status=${forch} — not a deployed state; 802.1X writes will be refused" ;;
  esac
  ok "node_type=${fnode} is_ones_controlled=${fones} ew_tenant_aware=${fewaware}"
  # Ownership decides whether ~57 east-west cases run or skip; a mismatch silently tests nothing.
  EXTMANAGED=$(python3 -c "import yaml;print(str(yaml.safe_load(open('testbed.yaml')).get('externally_managed',False)).lower())")
  [ "$EXTMANAGED" = "true" ] && [ "$fones" = "t" ] && \
    bad "testbed says externally_managed: true but ${FABRIC} IS ONES controlled"
  [ "$EXTMANAGED" = "false" ] && [ "$fones" = "f" ] && \
    bad "testbed says externally_managed: false but ${FABRIC} is externally managed"
fi

# ---------------------------------------------------------------- clean fabric
head_ "fabric is clean"
tn=$(psql_ "select count(*) from tenants where fabric_name='${FABRIC}';")
if [ "${tn:-0}" = "0" ]; then
  ok "0 tenants"
else
  names=$(psql_ "select string_agg(name, ', ') from tenants where fabric_name='${FABRIC}';")
  bad "${tn} tenant(s) left on ${FABRIC}: ${names} — delete them, the suite assumes a clean fabric"
fi
# A free GPU carries tenant_name = '' (not NULL) and gpu_status = 'Available', so test the
# emptiness, not the NULL-ness — `is not null` matches every unallocated row.
alloc=$(psql_ "select count(*) from gpus
               where fabric_name='${FABRIC}' and coalesce(tenant_name, '') <> '';")
total=$(psql_ "select count(*) from gpus where fabric_name='${FABRIC}';")
if [ "${alloc:-0}" = "0" ]; then
  ok "0 of ${total} GPUs allocated"
else
  bad "${alloc} of ${total} GPU(s) still allocated — release them, the suite assumes a clean fabric"
fi

# ---------------------------------------------------------------- token (fresh)
head_ "token"
# Minted per run: a token that expires mid-suite produces a wall of 401s that look like failures.
SECRET=$(docker exec ones-fm cat /app/certs/shared-common.json 2>/dev/null \
         | python3 -c "import sys,json;print(json.load(sys.stdin)['jwtEncoder'])" 2>/dev/null)
if [ -z "$SECRET" ]; then
  bad "could not read jwtEncoder from ones-fm:/app/certs/shared-common.json"
else
  python3 - "$SECRET" "$TOKEN_DAYS" > "${ONES_TOKEN_FILE}.new" <<'PY'
import sys, hmac, hashlib, base64, json, time
secret, days = sys.argv[1].encode(), int(sys.argv[2])
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b'=')
hdr = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(',', ':')).encode())
now = int(time.time())
# Endpoints differ in what they demand: dot1x wants fabric.read/deploy, tenant create and
# allocate want fabric.tenancy. Mint every permission so no case 403s on a technicality.
perms = ["fabric.read", "fabric.deploy", "fabric.tenancy",
         "device.read", "device.manage", "device.configure", "device.reboot", "device.upgrade",
         "device.backup", "device.restore", "device.rma.execute", "device.bootstrap.manage",
         "file.read", "file.manage"]
pl = b64(json.dumps({"username": "claude", "name": "claude", "role": "admin", "title": "admin",
                     "firstname": "c", "lastname": "c", "permissions": perms,
                     "iat": now, "exp": now + days * 86400}, separators=(',', ':')).encode())
msg = hdr + b'.' + pl
print((msg + b'.' + b64(hmac.new(secret, msg, hashlib.sha256).digest())).decode())
PY
  if [ -s "${ONES_TOKEN_FILE}.new" ]; then
    mv "${ONES_TOKEN_FILE}.new" "${ONES_TOKEN_FILE}"; chmod 600 "${ONES_TOKEN_FILE}"
    TOKEN=$(cat "${ONES_TOKEN_FILE}")
    ok "minted a fresh token, valid ${TOKEN_DAYS} days, 14 permissions"
  else
    rm -f "${ONES_TOKEN_FILE}.new"
    bad "token minting produced nothing"
    TOKEN=$(cat "${ONES_TOKEN_FILE}" 2>/dev/null)
  fi
fi
# Prove it against the live API rather than trusting the maths.
code=$(curl -sk -o /tmp/pf_fab.$$ -w '%{http_code}' --max-time 15 \
       "${ONES_URL}/fabrics" -H "Authorization: Bearer ${TOKEN}")
if [ "$code" = "200" ]; then
  ok "GET /fabrics 200 with the new token"
  grep -q "\"fabricName\":\"${FABRIC}\"" /tmp/pf_fab.$$ \
    && ok "${FABRIC} visible through the API" \
    || bad "${FABRIC} not returned by GET /fabrics"
else
  bad "GET /fabrics returned HTTP ${code} — the token is not accepted"
fi
rm -f /tmp/pf_fab.$$

# ---------------------------------------------------------------- topology
head_ "topology"
eval "$(python3 - <<'PY'
import yaml, shlex
t = yaml.safe_load(open('testbed.yaml'))
print("LEAF_IPS=%s"   % shlex.quote(' '.join(l['mgmt'] for l in t['leaves'])))
print("LEAF_NAMES=%s" % shlex.quote(' '.join(l['hostname'] for l in t['leaves'])))
print("HOST_RAILS=%s" % shlex.quote(' '.join(
    "%s=%s=%s" % (s['name'], s['ssh'], ','.join(r['dev'] for r in s['rails']))
    for s in t['servers'].values())))
PY
)"
# Cross-check the testbed's leaves against the ones ONES actually has for this fabric, so a
# testbed left over from another bed cannot pass preflight.
db_leaves=$(psql_ "select distinct leaf_hostname from gpus where fabric_name='${FABRIC}' order by 1;" | tr '\n' ' ')
if [ -n "$db_leaves" ]; then
  for n in $LEAF_NAMES; do
    echo " $db_leaves " | grep -q " $n " || bad "testbed leaf ${n} is not a leaf of ${FABRIC} in ONES"
  done
  ok "testbed leaves match ${FABRIC} in ONES: ${db_leaves}"
else
  warn "no gpus rows for ${FABRIC} — cannot cross-check the leaf list"
fi

# ---------------------------------------------------------------- switches
head_ "switches"
SSHO="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10"
read -r -a _ips <<<"$LEAF_IPS"; read -r -a _names <<<"$LEAF_NAMES"
for idx in "${!_ips[@]}"; do
  ip="${_ips[$idx]}"; name="${_names[$idx]}"
  ping -c1 -W2 "$ip" >/dev/null 2>&1 || { bad "${name} (${ip}) does not ping"; continue; }
  # 401 is the healthy answer: nginx is up and demanding auth. A refusal means FM cannot configure it.
  nv=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 "https://${ip}:8765/nvue_v1/" 2>/dev/null)
  [ "$nv" = "401" ] || { bad "${name} NVUE API on :8765 returned '${nv}' (expect 401)"; continue; }
  out=$(sshpass -p "${LEAF_PASSWORD}" ssh $SSHO "${LEAF_USER}@${ip}" \
        'printf "%s|%s|%s|%s" "$(hostname)" "$(nv config diff 2>/dev/null | wc -l)" \
         "$(nv config show -o commands 2>/dev/null | grep -c dot1x)" \
         "$(df --output=pcent / | tail -1 | tr -dc 0-9)"' 2>/dev/null)
  [ -n "$out" ] || { bad "${name} SSH failed"; continue; }
  IFS='|' read -r hn pending d1x disk <<<"$out"
  [ "$hn" = "$name" ] || warn "${ip} reports hostname '${hn}', testbed says '${name}'"
  if [ "$pending" != "0" ]; then
    bad "${name}: ${pending} uncommitted NVUE lines staged — a run would apply them"
  elif [ "${disk:-0}" -ge 90 ]; then
    bad "${name}: disk ${disk}% — applies will fail"
  else
    [ "$d1x" != "0" ] && warn "${name} carries ${d1x} dot1x lines (cleanup fixture will clear)"
    ok "${name} ${ip} reachable, nvue ok, pending=0 dot1x=${d1x} disk=${disk}%"
  fi
done

# ---------------------------------------------------------------- hosts and supplicants
head_ "hosts and supplicants"
# Without a supplicant every rail sits in `awaiting_authentication` forever: ONES configures the
# ports correctly and the tests still time out, which reads as a product bug. A rebuilt host comes
# back with no wpa_supplicant at all, so provision it here rather than only complain.
HSSH="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10"
hsh() { sshpass -p "${HOST_PASSWORD}" ssh $HSSH "${HOST_USER}@$1" "$2" 2>/dev/null; }

for triple in $HOST_RAILS; do
  sname="${triple%%=*}"; rest="${triple#*=}"; ip="${rest%%=*}"; devs="${rest#*=}"
  ping -c1 -W2 "$ip" >/dev/null 2>&1 || { bad "host ${sname} (${ip}) does not ping"; continue; }
  hn=$(hsh "$ip" 'hostname')
  [ -n "$hn" ] || { bad "host ${sname} (${ip}) up but SSH failed"; continue; }

  if ! hsh "$ip" 'command -v wpa_supplicant >/dev/null && echo y' | grep -q y; then
    warn "${hn}: wpa_supplicant missing — installing"
    # A rebuilt host boots with systemd-resolved but no upstream, so apt fails on DNS while
    # plain IP connectivity looks fine. Point the stub at a resolver before fetching.
    if ! hsh "$ip" 'timeout 8 getent hosts archive.ubuntu.com >/dev/null && echo y' | grep -q y; then
      hsh "$ip" 'IF=$(ip route show default | awk "{print \$5}" | head -1);
                 sudo resolvectl dns "$IF" 8.8.8.8 1.1.1.1; sudo resolvectl domain "$IF" "~."'
    fi
    hsh "$ip" 'sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q wpasupplicant >/dev/null 2>&1
               command -v wpa_supplicant >/dev/null && echo y' | grep -q y \
      && ok "${hn}: wpasupplicant installed" \
      || { bad "${hn}: could not install wpasupplicant"; continue; }
  else
    ok "${hn}: wpa_supplicant installed"
  fi

  # The template unit the suite drives (lib/host.py SUPPLICANT_UNITS).
  if ! hsh "$ip" 'test -f /etc/systemd/system/dot1x@.service && echo y' | grep -q y; then
    hsh "$ip" "sudo tee /etc/systemd/system/dot1x@.service >/dev/null <<'UNIT'
[Unit]
Description=802.1X supplicant on %i
After=network.target
[Service]
ExecStart=/sbin/wpa_supplicant -D wired -i %i -c /etc/wpa_supplicant/dot1x-%i.conf
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload"
    ok "${hn}: created dot1x@.service"
  fi

  wrote=0; started=0
  for dev in ${devs//,/ }; do
    if ! hsh "$ip" "test -f /etc/wpa_supplicant/dot1x-${dev}.conf && echo y" | grep -q y; then
      # EAP-MD5: raddb/mods-available/eap sets default_eap_type = md5 for this bed.
      hsh "$ip" "sudo mkdir -p /etc/wpa_supplicant && sudo tee /etc/wpa_supplicant/dot1x-${dev}.conf >/dev/null <<'CONF'
ctrl_interface=/run/wpa_supplicant
eapol_version=2
ap_scan=0
network={
    key_mgmt=IEEE8021X
    eap=MD5
    identity=\"${DOT1X_IDENTITY}\"
    password=\"${DOT1X_PASSWORD}\"
    eapol_flags=0
}
CONF
sudo chmod 600 /etc/wpa_supplicant/dot1x-${dev}.conf"
      wrote=$((wrote+1))
    fi
    if ! hsh "$ip" "systemctl is-active dot1x@${dev}.service 2>/dev/null" | grep -q '^active'; then
      hsh "$ip" "sudo systemctl enable --now dot1x@${dev}.service >/dev/null 2>&1"
      started=$((started+1))
    fi
  done
  [ "$wrote"   -gt 0 ] && ok "${hn}: wrote ${wrote} supplicant config(s)"
  [ "$started" -gt 0 ] && ok "${hn}: started ${started} supplicant unit(s)"

  down=$(hsh "$ip" "for d in ${devs//,/ }; do ip -br link show \$d 2>/dev/null | grep -q 'UP ' || echo \$d; done" | tr '\n' ' ')
  dead=$(hsh "$ip" "for d in ${devs//,/ }; do systemctl is-active dot1x@\$d.service 2>/dev/null | grep -q '^active' || echo \$d; done" | tr '\n' ' ')
  [ -n "$down" ] && bad "${hn}: rail link(s) down: ${down}" || ok "${hn}: all rail links up"
  [ -n "$dead" ] && bad "${hn}: supplicant not running on: ${dead}" || ok "${hn}: supplicant running on every rail"
done

# ---------------------------------------------------------------- FreeRADIUS
head_ "FreeRADIUS"
[ -d "${RADDB_DIR}" ] || bad "RADDB_DIR ${RADDB_DIR} missing"
[ -d "${RADIUS_OUTPUT_DIR}" ] || warn "RADIUS_OUTPUT_DIR ${RADIUS_OUTPUT_DIR} missing (the suite may create it)"
if pgrep -x freeradius >/dev/null 2>&1 || pgrep -x radiusd >/dev/null 2>&1; then
  ok "freeradius running"
else
  bad "freeradius is not running — every rail bind will time out"
fi

# The suite writes authorize-<fabric> and clients-<fabric>.conf, but FreeRADIUS only reads what
# its static config $INCLUDEs. Point those at a previous fabric and every rail silently fails to
# authorise. The symptom is nowhere near the cause, so repoint rather than only report.
retarget=0
for inc in "${RADDB_DIR}/clients.conf" "${RADDB_DIR}/mods-config/files/authorize"; do
  base=$(basename "$inc")
  [ -w "$inc" ] || { warn "${base} not writable — cannot check its include"; continue; }
  cur=$(grep -oE 'ones-dot1x/(clients|authorize)-[A-Za-z0-9_-]+(\.conf)?' "$inc" | head -1)
  [ -n "$cur" ] || { warn "${base} has no ones-dot1x include"; continue; }
  curfab=$(echo "$cur" | sed -E 's#.*/(clients|authorize)-##; s#\.conf$##')
  if [ "$curfab" = "$FABRIC" ]; then ok "${base} in sync with ${FABRIC}"; continue; fi
  want=$(echo "$cur" | sed -E "s#-${curfab}(\.conf)?\$#-${FABRIC}\1#")
  if [ ! -f "${RADDB_DIR}/${want}" ]; then
    bad "${base} points at ${curfab}, and ${want} does not exist — run the suite's radius sync first"
    continue
  fi
  [ -f "${inc}.preflight.bak" ] || cp "$inc" "${inc}.preflight.bak"
  sed -i "s#${cur}#${want}#" "$inc"
  ok "${base}: repointed ${curfab} -> ${FABRIC}"
  retarget=1
done
if [ "$retarget" = "1" ]; then
  if ${RADIUS_RESTART_CMD:-true} >/dev/null 2>&1; then
    for _ in $(seq 1 10); do
      sleep 1
      pgrep -x freeradius >/dev/null 2>&1 || pgrep -x radiusd >/dev/null 2>&1 && break
    done
    pgrep -x freeradius >/dev/null 2>&1 || pgrep -x radiusd >/dev/null 2>&1 \
      && ok "freeradius restarted on the ${FABRIC} includes" \
      || bad "freeradius did not come back after repointing — check its log"
  else
    bad "RADIUS_RESTART_CMD failed; the new includes are not loaded"
  fi
fi

# ---------------------------------------------------------------- GNS3 links
# The suite simulates a dead rail by suspending a GNS3 link. A run killed mid-test leaves it
# suspended, and the next run sees a rail that never authenticates with both ends admin-up —
# invisible from inside either VM. Only report: un-suspending a link held that way on purpose
# would be worse than failing here.
head_ "GNS3 links"
GNS3_CFG=/home/aviz/gfx_infra_scripts/gns3-topology-builder/config.json
if [ -r "$GNS3_CFG" ]; then
  susp=$(python3 - "$GNS3_CFG" <<'PY'
import json, sys, urllib.request, base64
cfg = json.load(open(sys.argv[1]))['gns3']
auth = base64.b64encode(("%s:%s" % (cfg['username'], cfg['password'])).encode()).decode()
def get(path):
    r = urllib.request.Request("http://127.0.0.1:3080/v2" + path,
                               headers={"Authorization": "Basic " + auth})
    return json.load(urllib.request.urlopen(r, timeout=10))
try:
    proj = [p for p in get("/projects") if p['status'] == 'opened']
    if not proj:
        sys.exit(0)
    pid = proj[0]['project_id']
    names = {n['node_id']: n['name'] for n in get("/projects/%s/nodes" % pid)}
    for l in get("/projects/%s/links" % pid):
        if l.get('suspend'):
            print(" <-> ".join("%s:a%s" % (names.get(p['node_id'], '?'), p.get('adapter_number'))
                               for p in l['nodes']))
except Exception:
    pass
PY
)
  if [ -n "$susp" ]; then
    while IFS= read -r l; do bad "GNS3 link suspended: ${l} — that rail can never authenticate"; done <<<"$susp"
  else
    ok "no suspended GNS3 links"
  fi
else
  warn "GNS3 config not readable — skipped suspended-link check"
fi

# ---------------------------------------------------------------- verdict
printf "\n"
if [ $fail -gt 0 ]; then
  printf "${RED}preflight FAILED: %d problem(s) on %s. Not running.${RST}\n" "$fail" "$FABRIC"
  exit 1
fi
printf "${GRN}preflight passed — %s is fit to run.${RST}\n" "$FABRIC"

if [ $# -gt 0 ]; then
  printf "\n== running pytest ==\n%s\n\n" "python3 -m pytest $*"
  exec python3 -m pytest "$@"
fi
