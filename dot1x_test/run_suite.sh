#!/bin/bash
# Background runner for the 802.1X end-to-end suite against fab_8dec.
#
# Smoke first: if the short path through the feature is broken there is no point spending hours
# on the full set. The full run follows only when smoke is green.
#
#   tmux attach -t dot1x-e2e        # watch it
#   tail -f dot1x_test/runs/latest-*.log
cd "$(dirname "$0")" || exit 1
. ./lab.env
STAMP=$(date +%Y%m%d-%H%M%S)
cd "$(dirname "$0")" || exit 1

run() {   # run <name> <pytest args...>
  local name=$1; shift
  local log="runs/${STAMP}-${name}.log"
  ln -sf "${STAMP}-${name}.log" "runs/latest-${name}.log"
  echo "=== ${name} started $(date -Is) ===" | tee "$log"
  python3 -m pytest "$@" -v --durations=25 \
      --junitxml="runs/${STAMP}-${name}.xml" >>"$log" 2>&1
  local rc=$?
  echo "=== ${name} finished $(date -Is), exit ${rc} ===" | tee -a "$log"
  tail -n 3 "$log"
  return $rc
}

run smoke -m smoke
if [ $? -ne 0 ]; then
  echo "SMOKE FAILED — stopping before the full run. See runs/${STAMP}-smoke.log"
  exit 1
fi

run full -m "not hardware and not manual"
echo "ALL DONE $(date -Is)"
