#!/usr/bin/env bash
# Host check for the implement → verify loop: a real (cheap) agent task in a
# temp repo whose first round can't pass verify, so round 2 has to fix it from
# the feedback. Prints PASS/FAIL/INFO per check. Costs one short agent run.
#
# Checks:
#   1. `ap run --task --verify` exits 0 after exactly 2 rounds
#   2. result.json records 2 rounds and stop_reason "passed"
#   3. round 2's task (task-2.md) carries the failing command and its output
#   4. output.log has the round 2 section, and the harness ran with its
#      continue args (INFO: shows the round 2 log head to eyeball the resume)
#   5. the exported branch has the fix
#
# Usage: scripts/check-loop.sh
#   AP_AGENT   agent to run (default: pi)
set -uo pipefail

AGENT=${AP_AGENT:-pi}
SESSION="vloop$$"
STATE="$HOME/.config/container-agents/$AGENT/$SESSION"
REPO=$(mktemp -d)
pass=0
fail=0

result() { # result PASS|FAIL|INFO message
  printf '%-4s %s\n' "$1" "$2"
  case $1 in PASS) pass=$((pass + 1)) ;; FAIL) fail=$((fail + 1)) ;; esac
}
show() { tail -n 8 <<<"$1" | while IFS= read -r line; do printf '       %s\n' "$line"; done; }
check() { # check LABEL CMD...: PASS if CMD succeeds
  if "${@:2}" >/dev/null 2>&1; then result PASS "$1"; else result FAIL "$1"; fi
}
cleanup() { rm -rf "$REPO" "$STATE"; }
trap cleanup EXIT

command -v ap >/dev/null || { result FAIL "ap is on PATH"; exit 1; }
cd "$REPO" || exit 1
git init -q -b main
git -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m init
cat >.agent-pod.yaml <<EOF
agent: $AGENT
verify:
  commands:
    - test -f attempt.txt
    - 'test -f fixed.txt || { echo "MISSING fixed.txt: create it containing ok"; exit 1; }'
  rounds: 3
EOF

out=$(ap run --session "$SESSION" --verify --task \
  "Create a file attempt.txt containing hi and commit it. Do nothing else: no other files." 2>&1)
code=$?
run=$(ls -d "$STATE/.runs/"*/ 2>/dev/null | sort | tail -n 1)
if [ "$code" = 0 ]; then result PASS "the loop passes (exit 0)"; else
  result FAIL "the loop passes (exit $code)" && show "$out"
fi
if [ -z "$run" ]; then
  result FAIL "a run folder exists under $STATE/.runs"
else
  json=$(cat "${run}result.json" 2>/dev/null)
  check "result.json: stop_reason passed" grep -q '"stop_reason": "passed"' <<<"$json"
  rounds=$(grep -c '"task_file"' <<<"$json")
  # one top-level task_file plus one per round
  if [ "$rounds" = 3 ]; then result PASS "result.json: 2 rounds"; else
    result FAIL "result.json: 2 rounds (found $((rounds - 1)))"
  fi
  check "task-2.md has the failing command and its output" \
    grep -q 'MISSING fixed.txt' "${run}task-2.md"
  check "output.log has the round 2 section" grep -q '=== agent-pod: round 2/3 ===' "${run}output.log"
  result INFO "round 2 log head (should read as a continued conversation):"
  show "$(sed -n '/=== agent-pod: round 2/,$p' "${run}output.log" | head -n 8)"
fi
branch=$(git for-each-ref --format='%(refname:short)' "refs/heads/agent/*/$SESSION/main" | head -n 1)
check "the exported branch has the fix" git cat-file -e "${branch:-missing}:fixed.txt"

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
