#!/usr/bin/env bash
# setup-supplicant.sh — 802.1X supplicants on an Ubuntu GPU host, one per fabric rail.
#
# Run it ON the host, as root or as a user with sudo. It is idempotent: running it twice
# changes nothing the second time. See README.md for driving it across several hosts.
#
#   sudo ./setup-supplicant.sh                       # discover rails, install, enable
#   sudo ./setup-supplicant.sh --dns '192.168.122.1 8.8.8.8'
#   sudo ./setup-supplicant.sh --rails ens4,ens5,ens6
#   ./setup-supplicant.sh --verify                   # check only, no changes
#
# What it does, in order:
#   1. /etc/hosts        127.0.1.1 -> this host's name, so sudo stops paying a DNS timeout
#   2. DNS               optional, through resolved.conf — only with --dns
#   3. wpasupplicant     installed if missing
#   4. wpa_supplicant.service   masked; it is the wireless-oriented stock unit
#   5. wired.conf        /etc/wpa_supplicant/wired.conf, mode 0600
#   6. dot1x@.service    one supervised supplicant per rail, Restart=always
#   7. enable --now      one instance per discovered rail
#   8. verify            every instance active, and its last EAPOL line

set -euo pipefail

IDENTITY=fabric_user
PASSWORD=fabric_pass
PASSWORD_FILE=
EAP=MD5
RAILS=
RAIL_PREFIX='^172[.]'
DNS=
CONF=/etc/wpa_supplicant/wired.conf
UNIT=/etc/systemd/system/dot1x@.service
WANTS=/etc/systemd/system/multi-user.target.wants
DRY_RUN=0
VERIFY_ONLY=0
PRUNE=0

usage() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
    cat <<'EOF'

Options:
  --identity NAME        EAP identity               (default: fabric_user)
  --password PASS        EAP password               (default: fabric_pass)
  --password-file PATH   read the password from a file instead (first line, no trailing newline)
  --eap METHOD           EAP method                 (default: MD5)
  --rails a,b,c          rails to configure; skips discovery
  --rail-prefix REGEX    discover rails by their IPv4 address  (default: ^172\.)
  --dns "A B"            write DNS=A B into /etc/systemd/resolved.conf and restart it
  --prune                disable dot1x@ instances for interfaces that are no longer rails
  --verify               report state and exit; change nothing
  --dry-run              print what would change; change nothing
  -h, --help             this text

The identity and password must match the RADIUS `authorize` rules generated for the fabric
(tools/dot1x-radius/ones_radius_sync.py). wired.conf holds the password in cleartext, so it is
written 0600 and root-owned.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --identity)       IDENTITY=$2; shift 2 ;;
        --password)       PASSWORD=$2; shift 2 ;;
        --password-file)  PASSWORD_FILE=$2; shift 2 ;;
        --eap)            EAP=$2; shift 2 ;;
        --rails)          RAILS=$(echo "$2" | tr ',' ' '); shift 2 ;;
        --rail-prefix)    RAIL_PREFIX=$2; shift 2 ;;
        --dns)            DNS=$2; shift 2 ;;
        --prune)          PRUNE=1; shift ;;
        --verify)         VERIFY_ONLY=1; shift ;;
        --dry-run)        DRY_RUN=1; shift ;;
        -h|--help)        usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

# ------------------------------------------------------------------ plumbing

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

# --dry-run and --verify touch nothing, so they do not need root at all.
SUDO=
if [ "$(id -u)" -ne 0 ] && [ "$DRY_RUN" != 1 ] && [ "$VERIFY_ONLY" != 1 ]; then
    command -v sudo >/dev/null 2>&1 || die "not root and no sudo"
    # -n so a password prompt fails loudly here instead of hanging halfway through.
    sudo -n true 2>/dev/null || die "sudo needs a password — run as root, or 'sudo -v' first"
    SUDO=sudo
fi

# Every change goes through run(), so --dry-run and --verify are honoured in one place.
run() {
    if [ "$DRY_RUN" = 1 ] || [ "$VERIFY_ONLY" = 1 ]; then
        printf '  would: %s\n' "$*"
        return 0
    fi
    $SUDO "$@"
}

# write_file <path> <mode> — content on stdin
write_file() {
    local path=$1 mode=$2 content
    content=$(cat)
    if [ -e "$path" ]; then
        if printf '%s\n' "$content" | $SUDO cmp -s - "$path" 2>/dev/null; then
            say "  $path already correct"
            return 0
        fi
        # wired.conf is 0600: an unprivileged --dry-run cannot read it to compare.
        if [ ! -r "$path" ] && [ "$(id -u)" -ne 0 ] && [ -z "$SUDO" ]; then
            say "  $path exists — cannot compare without root"
            return 0
        fi
    fi
    if [ "$DRY_RUN" = 1 ] || [ "$VERIFY_ONLY" = 1 ]; then
        say "  would write $path (mode $mode)"
        return 0
    fi
    printf '%s\n' "$content" | $SUDO tee "$path" >/dev/null
    $SUDO chmod "$mode" "$path"
    say "  wrote $path (mode $mode)"
}

if [ -n "$PASSWORD_FILE" ]; then
    [ -r "$PASSWORD_FILE" ] || die "cannot read $PASSWORD_FILE"
    PASSWORD=$(head -1 "$PASSWORD_FILE")
fi

HOSTNAME_SHORT=$(hostname)
say "host      : $HOSTNAME_SHORT"
if [ -r /etc/os-release ]; then
    say "os        : $(. /etc/os-release; echo "$PRETTY_NAME")"
fi
say "identity  : $IDENTITY  (eap $EAP)"
[ "$VERIFY_ONLY" = 1 ] && say "mode      : verify only"
[ "$DRY_RUN" = 1 ]     && say "mode      : dry run"

# ------------------------------------------------------------------ 1. /etc/hosts

if [ "$VERIFY_ONLY" != 1 ]; then
    step "/etc/hosts"
    if grep -qE "^127\.0\.1\.1[[:space:]]+${HOSTNAME_SHORT}([[:space:]]|$)" /etc/hosts; then
        say "  127.0.1.1 already resolves $HOSTNAME_SHORT"
    elif grep -qE "^127\.0\.1\.1" /etc/hosts; then
        # A stale name here makes every sudo wait out a DNS lookup before it runs.
        run sed -i "s/^127\.0\.1\.1.*/127.0.1.1 ${HOSTNAME_SHORT}/" /etc/hosts
        say "  127.0.1.1 -> $HOSTNAME_SHORT"
    else
        run sh -c "printf '127.0.1.1 %s\n' '$HOSTNAME_SHORT' >> /etc/hosts"
        say "  appended 127.0.1.1 $HOSTNAME_SHORT"
    fi
fi

# ------------------------------------------------------------------ 2. DNS

if [ -n "$DNS" ] && [ "$VERIFY_ONLY" != 1 ]; then
    step "DNS"
    # resolved.conf, not netplan: the netplan file is cloud-init generated and on these hosts
    # names an interface that does not exist.
    if grep -qE '^DNS=' /etc/systemd/resolved.conf; then
        run sed -i "s/^DNS=.*/DNS=${DNS}/" /etc/systemd/resolved.conf
    else
        run sed -i "s/^#\?DNS=.*/DNS=${DNS}/" /etc/systemd/resolved.conf
    fi
    run systemctl restart systemd-resolved
    if [ "$DRY_RUN" != 1 ]; then
        say "  $(grep -E '^DNS=' /etc/systemd/resolved.conf || echo 'DNS= not set')"
    fi
fi

# ------------------------------------------------------------------ 3. wpasupplicant

step "wpasupplicant"
if command -v wpa_supplicant >/dev/null 2>&1; then
    say "  $(wpa_supplicant -v 2>/dev/null | head -1)  ($(command -v wpa_supplicant))"
elif [ "$VERIFY_ONLY" = 1 ]; then
    warn "wpa_supplicant is not installed"
else
    say "  not installed — installing"
    run apt-get update
    run env DEBIAN_FRONTEND=noninteractive apt-get install -y wpasupplicant
    if [ "$DRY_RUN" != 1 ]; then
        command -v wpa_supplicant >/dev/null 2>&1 \
            || die "install failed — check DNS and apt sources, then rerun with --dns"
        say "  $(wpa_supplicant -v | head -1)"
    fi
fi

# ------------------------------------------------------------------ 4. mask the stock unit

if [ "$VERIFY_ONLY" != 1 ]; then
    step "stock wpa_supplicant.service"
    if [ "$(systemctl is-enabled wpa_supplicant.service 2>/dev/null)" = masked ]; then
        say "  already masked"
    else
        run systemctl disable --now wpa_supplicant.service || true
        run systemctl mask wpa_supplicant.service
        [ "$DRY_RUN" = 1 ] || say "  masked"
    fi
fi

# ------------------------------------------------------------------ 5. wired.conf

if [ "$VERIFY_ONLY" != 1 ]; then
    step "$CONF"
    run install -d -m 0755 /etc/wpa_supplicant
    write_file "$CONF" 0600 <<EOF
ctrl_interface=/run/wpa_supplicant
eapol_version=2
ap_scan=0
fast_reauth=1

network={
    key_mgmt=IEEE8021X
    eap=${EAP}
    identity="${IDENTITY}"
    password="${PASSWORD}"
    eapol_flags=0
}
EOF
fi

# ------------------------------------------------------------------ 6. dot1x@.service

if [ "$VERIFY_ONLY" != 1 ]; then
    step "$UNIT"
    write_file "$UNIT" 0644 <<EOF
[Unit]
Description=802.1X supplicant on %i
BindsTo=sys-subsystem-net-devices-%i.device
After=sys-subsystem-net-devices-%i.device

[Service]
Type=simple
ExecStart=/usr/sbin/wpa_supplicant -D wired -i %i -c ${CONF}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    run systemctl daemon-reload
fi

# ------------------------------------------------------------------ 7. rails

step "rails"
if [ -z "$RAILS" ]; then
    # Not "every en* except management": that sweeps in uncabled NICs — 15 of them on one lab
    # host, of which 7 are dark. A rail is an interface holding a fabric address.
    # Bridges and virtual interfaces also live in 172.16/12 — docker0 is 172.17.0.1 — so the
    # address filter alone is not enough on a host that runs containers.
    RAILS=$(ip -4 -o addr show \
            | awk -v p="$RAIL_PREFIX" '$4 ~ p {print $2}' \
            | grep -vE '^(lo|docker|br-|virbr|veth|tun|tap|bond|vlan)' \
            | sort -u -V | tr '\n' ' ' || true)
    say "  discovered by address $RAIL_PREFIX"
fi
RAILS=$(echo "$RAILS" | xargs)
[ -n "$RAILS" ] || die "no rails found — check --rail-prefix, or pass --rails"
say "  $RAILS"
say "  count = $(echo "$RAILS" | wc -w)"

if [ "$VERIFY_ONLY" != 1 ]; then
    for dev in $RAILS; do
        run systemctl enable --now "dot1x@${dev}"
    done
    say "  enabled: $RAILS"
fi

# Instances enabled for interfaces that are no longer rails — a rail renamed or recabled.
STALE=
for link in "$WANTS"/dot1x@*.service; do
    [ -e "$link" ] || continue
    inst=$(basename "$link"); inst=${inst#dot1x@}; inst=${inst%.service}
    case " $RAILS " in *" $inst "*) continue ;; esac
    STALE="$STALE $inst"
done
STALE=$(echo "$STALE" | xargs)
if [ -n "$STALE" ]; then
    if [ "$PRUNE" = 1 ]; then
        for dev in $STALE; do run systemctl disable --now "dot1x@${dev}"; done
        say "  pruned: $STALE"
    else
        warn "enabled for non-rail interfaces:$([ -n "$STALE" ] && echo " $STALE") — rerun with --prune to remove"
    fi
fi

# ------------------------------------------------------------------ 8. verify

step "verify"
if [ "$DRY_RUN" = 1 ]; then
    say "  dry run — nothing to verify"
    exit 0
fi

failed=0
rejected=0
for dev in $RAILS; do
    state=$(systemctl is-active "dot1x@${dev}" 2>/dev/null || true)
    boot=$(systemctl is-enabled "dot1x@${dev}" 2>/dev/null || true)
    # The last EAPOL line is the whole story: "Associated with 01:80:c2:00:00:03" means the
    # supplicant is emitting and waiting; EAP-SUCCESS means RADIUS answered.
    last=$(journalctl -u "dot1x@${dev}" --no-pager -o cat 2>/dev/null \
           | grep -E 'Associated|EAP-SUCCESS|EAP-FAILURE' | tail -1 || true)
    printf '  %-8s %-8s %-9s %s\n' "$dev" "${state:-unknown}" "${boot:-unknown}" "${last:-(no EAPOL yet)}"
    [ "$state" = active ] || failed=1
    case "$last" in *EAP-FAILURE*) rejected=1 ;; esac
done

running=$(pgrep -c wpa_supplicant 2>/dev/null || true)
say ""
say "  wpa_supplicant processes: ${running:-0} (expected $(echo "$RAILS" | wc -w))"

if [ "$failed" = 1 ]; then
    die "at least one rail's supplicant is not running — journalctl -u dot1x@<rail>"
fi

cat <<'EOF'

Supplicants are up. There is no EAP-SUCCESS until the fabric runs 802.1X and the server is
allocated to a tenant: with no authenticator on the wire, "Associated with 01:80:c2:00:00:03"
is the correct and final state. Once ONES applies the configuration these authenticate on
their own, with no action on the host.
EOF

if [ "$rejected" = 1 ]; then
    cat <<'EOF'
EAP-FAILURE means something is challenging and rejecting: the leaf runs 802.1X and RADIUS has
no accepting rule for that port — or the identity here does not match the one in its rules.
Nothing to fix on the host; regenerate the RADIUS rules (tools/dot1x-radius/).
EOF
fi
