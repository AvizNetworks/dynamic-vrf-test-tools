#!/bin/bash
# log.sh "<description>" <command...>
#
# Runs a command, prints its output, and appends BOTH the command and its verbatim
# output to a markdown transcript. Credentials are redacted on the way in.
#
# This is what produced docs/dot1x-tenant-allocation/api-test-phase7-transcript.md.
#
#   export TRANSCRIPT=./run.md
#   ./log.sh "allocate the server" curl -sk -X PATCH ... 
#
# Write headings that describe the RESULT, not your expectation. In phase 7 several
# headings were written before their command ran and ended up contradicting their own
# output; they had to be corrected afterwards.

TR="${TRANSCRIPT:-./transcript.md}"
[ $# -ge 2 ] || { echo "usage: TRANSCRIPT=file $0 \"<description>\" <command...>" >&2; exit 2; }
desc="$1"; shift

redact() {
  sed -e 's#eyJhbGciOiJIUzI1NiI[A-Za-z0-9._-]*#$TOKEN#g' \
      ${ONES_URL:+-e "s#${ONES_URL}#\$ONES#g"} \
      ${SWITCH_PW:+-e "s#${SWITCH_PW//\$/\\$}#***#g"} \
      ${HOST_PW:+-e "s#${HOST_PW}#***#g"} \
      ${DOT1X_SHARED_SECRET:+-e "s#${DOT1X_SHARED_SECRET}#***#g"} \
      ${DOT1X_PASSWORD:+-e "s#${DOT1X_PASSWORD}#***#g"}
}

pretty=$(printf '%q ' "$@" | redact)
{ echo; echo "### $desc"; echo '```console'; echo "\$ $pretty"; } >> "$TR"
out=$("$@" 2>&1); rc=$?
{ echo "$out" | redact; echo '```'; echo "_exit=$rc · $(date -u '+%Y-%m-%dT%H:%M:%SZ')_"; } >> "$TR"
echo "$out"; echo "[exit=$rc]"
exit $rc
